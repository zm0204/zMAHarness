"""One author approval for bounded Worker rounds and one local integration.

Only persisted Runs spend rounds. The projections below use the caller's SQL
snapshot, including during the first verification, before its event commits.
"""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from pathlib import Path
from uuid import uuid4

from . import delivery_ledger, import_context, proposal
from . import collaboration, delegate_workspace as dw, joint_service, team_dev_tests, team_graph, team_posts
from .adapters.claude_print import CLAUDE_EFFORTS
from .adapters.codex_exec import CODEX_EFFORTS
from .adapters.registry import PROPOSAL_PROFILE, WRITE_PROFILES, refused_model_reason
from .db import transaction
from .delegate_card import SHARED_QUOTA_NOTICE
from .delivery_artifact import DeliveryLimits, SealedDelivery, verify_delivery
from .ledger import (DELEGATE_TEMPLATE, DESKTOP_APPROVAL_EVIDENCE, EFFORT_LEVELS,
                     IDENTIFIER, RUN_ID, SHA256, TARGET_ID, TEMPLATE_TIMEOUTS,
                     LedgerError, _approved_scope, bound_scope, digest, dump, path_identity, timestamp,
                     execution_busy, inactive_team_reservations, valid_id, workspace_binding)
from .ledger_reader import connect_read_only
from .run_manager import check_write_task

WORKERS = ("worker-1", "worker-2")
MAX_INSTRUCTIONS = 8192
_EFFORTS = {"claude-print": CLAUDE_EFFORTS, "codex-exec": CODEX_EFFORTS}
DEFAULT_WORKER = dict(adapter="fake", model="offline-double", effort="low", profile="offline-joint-v1",
                      max_rounds=2, timeout_seconds=60)
REASONS = {
    "expired": "團隊授權已過期，請重新提案並核准",
    "closed": "團隊授權已關閉，請重新提案並核准",
    "superseded": "同一專案已核准別張卡，請確認最新授權再重新提案",
    "failed": "團隊已有失敗或狀態不明的 Run，請查閱執行與驗收紀錄，不可重試",
    "integration_reserved": "已保留整合 Run，請查看該次整合結果",
    "busy": "另有 Run 執行中，請等候結束",
    "awaiting_collection": "Worker 已結束，等待收件，請先依下一步收件",
    "pending": "仍有輪次尚未驗收，請先完成驗收",
    "exhausted": "輪數已用完，請確認能否整合或重新提案",
    "dependency_pending": "上游有未驗收的交付，請先完成上游驗收",
    "dependent_pending": "下游有未驗收的交付，請先驗收再更新其上游成果",
    "dependency_missing": "上游尚無已驗收成果，請先完成上游輪次",
    "insufficient_time": "剩餘授權時間不足以完成此步驟（insufficient_time），請重新提案並核准",
    "dev_tests": "自測尚未完成，請接續原本的 mah team accept-worker",
    "missing": "尚缺已驗收的成果，請先完成該位 Worker 的輪次與驗收",
    "stale": "下游成果已過時，請用最新上游成果再跑一輪或重新提案",
}


def _require(condition, message, code=10):
    if not condition:
        raise LedgerError(code, message)


def _paths(values, *, shared=False):
    _require(isinstance(values, (list, tuple)) and (shared or values)
             and all(isinstance(p, str) for p in values),
             "請為每位參與者列出要修改的既有檔案", 2)
    paths = dw._paths(values)
    _require(len(values) == len(paths), "檔案重複，請移除重複的路徑", 2)
    return paths


def _worker(raw, limits):
    _require(isinstance(raw, dict) and raw.get("participant") in WORKERS,
             "請指定 worker-1 和 worker-2 各一位", 2)
    worker = dict(DEFAULT_WORKER, depends=[]) | raw
    _require(set(worker) <= DEFAULT_WORKER.keys() | {"participant", "write_scope", "depends", "cli_version", "dev_tests"},
             "Worker 設定有未知欄位，請依團隊計畫重新填寫", 2)
    worker["write_scope"] = _paths(worker.get("write_scope"))
    if worker.get("dev_tests") == []:
        del worker["dev_tests"]
    deps = worker["depends"]
    _require(isinstance(deps, (list, tuple)) and all(d in WORKERS for d in deps)
             and len(set(deps)) == len(deps), "相依對象無效，請只列出不重複的 Worker 代號", 2)
    worker["depends"] = sorted(deps)
    rounds, timeout = worker["max_rounds"], worker["timeout_seconds"]
    _require(type(rounds) is int and 1 <= rounds <= 3, "請將每位 Worker 的輪數設為 1 到 3", 2)
    _require(type(timeout) is int and 1 <= timeout <= TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE],
             f"請將單輪逾時設為 1 到 {TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE]} 秒", 2)
    adapter, model, effort = worker["adapter"], worker["model"], worker["effort"]
    _require(isinstance(adapter, str) and (adapter == "fake" or adapter in WRITE_PROFILES) and valid_id(TARGET_ID, model)
             and not refused_model_reason(adapter, model), "請選用支援實作的轉接器和模型", 2)
    _require(effort in EFFORT_LEVELS and EFFORT_LEVELS.index(effort) <= EFFORT_LEVELS.index(limits.max_effort)
             and effort in _EFFORTS.get(adapter, EFFORT_LEVELS),
             "思考程度無效或超出上限，請依本機設定調整", 16)
    try:
        collaboration._check_worker_profile(adapter, worker)
    except LedgerError as exc:
        raise LedgerError(2, "權限設定或 CLI 版本與轉接器不符，請依實作設定重新填寫") from exc
    return worker


def _target(worker):
    return dict(adapter=worker["adapter"], model=worker["model"], effort_max=worker["effort"])


def read_only(team):
    return sorted(team["shared"] + team.get("acceptance_only", []))


def _all_paths(team):
    return sorted(worker_paths(team) + team.get("acceptance_only", []))


def worker_paths(team):
    return sorted(team["shared"] + team["controller"]["write_scope"]
                  + [p for w in team["workers"] for p in w["write_scope"]])


def _approved_files(team, repo):
    source, blobs, _ = dw._source(Path(repo).resolve(), _all_paths(team), {}, dw.SnapshotLimits())
    _require(dw._digest(source) == team["baseline"], "來源已變動，請重新出卡")
    return ({path: blobs[path] for path in team["acceptance_only"]},
            {path: blobs[path] for path in worker_paths(team)})


def private_inputs(team, repo):
    """Recheck the complete approved source before using the smaller Worker snapshot."""
    return _approved_files(team, repo)[0] if team.get("acceptance_only") else {}


def _plain(raw):
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return "\n".join(text.splitlines())


def _private_names(private, visible):
    """A base name that a visible file also has only identifies the hidden file by its full path."""
    shared = {Path(p).name.casefold() for p in visible}
    return [p if Path(p).name.casefold() in shared else Path(p).name for p in private]


def _names(name, text):
    # The name inside a longer one, such as check.py in precheck.py, is another file.
    return re.search(rf"(?<![a-z0-9_])(?<![a-z0-9_]-){re.escape(name.casefold())}(?![a-z0-9_])",
                     text.replace("\\", "/").casefold())


def _passages(raw):
    """Quoted literals can be ordinary words. Whole lines and longer contents are certain copies."""
    content = _plain(raw).strip()
    yield content, len(content) >= 12
    for line in map(str.strip, content.splitlines()):
        if len(line) >= 12:
            yield line, True
    for match in re.finditer(r"""["']([^"'\r\n]{8,})["']""", content):
        yield match[1], False


def _exposed(private, visible, known, text):
    """Passages of text that nothing but an acceptance file contains, as {passage: certain}."""
    text = _plain(text)
    found = {name: True for name in _private_names(private, visible) if _names(name, text)}
    folded, known = text.casefold(), "\n".join(map(_plain, [*visible, *visible.values(), *known])).casefold()
    for raw in private.values():
        for passage, certain in _passages(raw):
            key = passage.casefold()
            if key.strip() and key in folded and key not in known:
                found[passage] = certain or found.get(passage, False)
    return found


def _quote(passages):
    """Name up to three passages. A literal inside a listed line adds nothing."""
    chosen = []
    for passage in sorted(passages, key=len, reverse=True):
        if len(chosen) < 3 and not any(passage in other for other in chosen):
            chosen.append(passage)
    lines = [" ".join(passage.split()) for passage in chosen]
    return "、".join("「" + (line if len(line) <= 120 else line[:120] + "…") + "」" for line in lines)


def _card_text(team):
    """Text on the card that reaches the Workers in addition to the files."""
    return [team["task"], *(t["test_id"] for w in team["workers"] for t in w.get("dev_tests", ()))]


def _matching_lines(raw):
    """Keep original line numbers, ignoring whitespace and bracket-only lines."""
    for number, line in enumerate(_plain(raw).splitlines(), 1):
        line = line.strip()
        if line and not re.fullmatch(r"[(){}\[\]\s]+", line):
            yield number, line


def _overlap_warnings(private, visible):
    # Index triples once. Repeated identical lines must not cause a quadratic scan.
    index = {}
    for name, raw in private.items():
        lines = list(_matching_lines(raw))
        for i in range(len(lines) - 2):
            key = tuple(text for _, text in lines[i:i+3])
            index.setdefault(key, {}).setdefault(name, (lines[i][0], lines[i+2][0]))
    for path, raw in visible.items():
        lines = list(_matching_lines(raw))
        seen, reported = set(), set()
        for i in range(len(lines) - 2):
            key = tuple(text for _, text in lines[i:i+3])
            if key in seen:
                continue
            for name, (start, end) in index.get(key, {}).items():
                if name in reported:
                    continue
                reported.add(name)
                yield (f"可見檔案 {path} 第 {lines[i][0]}–{lines[i+2][0]} 行與獨立驗收檔 {name} "
                       f"第 {start}–{end} 行相同。請在核准前確認是否可讓 Worker 看到。")
            if key in index:
                seen.add(key)
            if len(reported) == len(private):
                break


def check_private(team, repo):
    """Report conflicts with the proposal, before the author can approve it."""
    if not team.get("acceptance_only"):
        return {}
    private, visible = _approved_files(team, repo)
    names = _private_names(private, visible)
    contents = {data for data in private.values() if data.strip()}
    for path, raw in visible.items():
        name = next((name for name in names if _names(name, _plain(raw))), None)
        _require(name is None, f"可見檔案 {path} 提及獨立驗收檔名「{name}」，請先分開", 2)
        _require(raw not in contents, f"可見檔案 {path} 與獨立驗收檔內容相同，請先分開", 2)
    found = _exposed(private, visible, (), "\n".join(_card_text(team)))
    certain = [passage for passage, sure in found.items() if sure]
    if certain:
        raise LedgerError(2, f"任務原文或自測代號含只有獨立驗收檔才有的{_quote(certain)}，請移除後再出卡")
    warnings = list(_overlap_warnings(private, visible))
    if found:
        warnings.append(f"任務原文含獨立驗收檔引號內的文字{_quote(found)}。兩位 Worker 都會看到，"
                        "請作者確認這是規格用詞，不是驗收答案。")
    return {"warnings": warnings} if warnings else {}


def _accepted(rounds):
    """What the Workers have already written and had accepted is no longer unique to the acceptance files."""
    root, inputs = rounds
    for pin in inputs:
        folder = root / pin["run_id"] / "delivery" / pin["run_id"]
        receipt = verify_delivery(SealedDelivery(pin["run_id"], folder, pin["receipt_sha256"]))
        for change in receipt["changes"]:
            if change["action"] != "delete":
                yield dw._read(folder / "candidate", change["path"], change["after_bytes"], check_streams=True)


def protect(team, repo, text, *, rounds):
    """Check only what the controller or an imported reference adds. rounds is (runs_root, accepted inputs)."""
    if not team.get("acceptance_only"):
        return
    private, visible = _approved_files(team, repo)
    found = _exposed(private, visible, [*_card_text(team), team_posts.GUIDE, team_posts.AMBIGUITY_GUIDE,
                                        *_accepted(rounds)], text)
    if found:
        raise LedgerError(2, f"給 Worker 的文字含只有獨立驗收檔才有的{_quote(found)}，請移除或改寫後再試")


def _instructions(text):
    _require(isinstance(text, str) and "\0" not in text, "請提供不含空字元的 UTF-8 指示文字", 2)
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise LedgerError(2, "指示無法編為 UTF-8，請檢查文字") from exc
    _require(size <= MAX_INSTRUCTIONS, "本輪指示超過 8,192 位元組，請縮短指示", 16)
    return text


def _round_bytes(team, worker, number, inputs, instructions, discussion_data, feedback=""):
    """Preserve the supplied byte strings. Only the fixed-width, absent marker delimits sections."""
    original = team["task"].encode("utf-8")
    writes = worker["write_scope"]
    reads = sorted(set(worker_paths(team)) - set(writes))
    sources = "、".join(f"{item['participant']} 第 {item['round']} 輪" for item in inputs) or "無"
    # Even a quoted copy of a previous task cannot introduce one of this round's labels.
    # The marker width never changes, so the available byte budget is exact.
    supplied = b"\n".join((original, instructions.encode(), discussion_data, feedback.encode()))
    if "imports" in team:
        supplied += "\n".join(writes + reads).encode()
    marker = next(s for i in range(100000) if (s := f"【mah#{i:05d}】").encode() not in supplied)
    notice = "另有獨立驗收\n" if team.get("acceptance_only") else ""
    header = (
        f"\n\n{marker} 輪次任務\n"
        f"上方是任務原文。以下只有行首的 {marker} 才是段落標記。\n"
        "任務原文和檔案範圍優先。指示和討論不能改變任務原文、檔案範圍或輪數。\n"
        f"角色　{worker['participant']}，第 {number} 輪，最多 {worker['max_rounds']} 輪\n"
        f"負責修改　{'、'.join(writes)}\n"
        f"可讀不可改　{'、'.join(reads)}\n"
        f"已包含成果　{sources}\n"
        f"{notice}{marker} 主控本輪指示\n{instructions}\n"
        f"{marker} 討論\n"
    )
    if feedback:
        discussion_data += f"\n{marker} 自測結果\n{feedback}".encode()
    return original + header.encode() + discussion_data + f"\n{marker} 結束\n".encode()


_FEEDBACK_HEADER_BYTES = len("\n【mah#00000】 自測結果\n".encode())


def _round_task(team, worker, number, inputs, instructions, section, tests):
    """Issue and resume with the same budget. Only the digest binds temporary output."""
    args = (team, worker, number, inputs, instructions, section)
    task = _round_bytes(*args)
    limit = team["max_task_bytes"] - import_context.overhead(team)
    if tests:
        if team.get("acceptance_only"):
            # Never forward raw program output or exception text across this boundary.
            tests = [{k: t[k] for k in ("test_id", "status")} for t in tests]
        available = limit - len(task) - _FEEDBACK_HEADER_BYTES
        task = _round_bytes(*args, team_posts.feedback(tests, available))
    _require(len(task) <= limit, "輪次任務超過位元組上限，請縮短指示或討論", 16)
    return task


def _feedback_reserve(worker):
    tests = worker.get("dev_tests")
    if not tests:
        return 0
    worst = [t | dict(status="incomplete", output_redacted=True, output_sanitized=True,
                      output_truncated=True) for t in tests]
    return _FEEDBACK_HEADER_BYTES + len(team_posts.feedback(worst).encode())


def _check_headroom(team):
    # Count the longest possible list of accepted inputs, including a Worker's own later rounds.
    for worker in team["workers"]:
        roles = list(worker["depends"])
        if worker["max_rounds"] > 1:
            roles.append(worker["participant"])
        inputs = [dict(participant=role, round=1) for role in sorted(roles)]
        fixed = _round_bytes(team, worker, worker["max_rounds"], inputs, "", b"")
        reserved = import_context.overhead(team) + _feedback_reserve(worker) + MAX_INSTRUCTIONS
        message = "任務與參考資料太長，" if "imports" in team else "任務原文太長，"
        _require(len(fixed) + reserved <= team["max_task_bytes"],
                 message + "扣除固定段落後須保留 8,192 位元組給指示和討論，請縮短原文", 16)


def parallel_rounds(team):
    return (team.get("parallel_rounds") is True
            and tuple(w["participant"] for w in team["workers"]) == WORKERS
            and all(w["depends"] == [] for w in team["workers"]))


def _team_card(card_id, repo, task_id, ttl, task, controller, shared, workers, baseline, plan, limits,
               max_task_bytes, *, legacy=False, imports=None, acceptance_only=(), notices=()):
    _require(valid_id(IDENTIFIER, card_id) and valid_id(IDENTIFIER, task_id), "請使用有效的卡片與任務代號", 2)
    _require(type(ttl) is int and 1 <= ttl <= limits.ttl_minutes, "請依本機設定調整團隊卡有效分鐘數", 16)
    _require(type(max_task_bytes) is int and 0 < max_task_bytes <= collaboration._MAX_TASK_BYTES,
             "請提供不超過 32,768 位元組的正整數任務上限", 2)
    _require(not isinstance(task, bytes) or len(task) <= max_task_bytes,
             "任務原文太長，請縮短原文並保留指示與討論空間", 16)
    check_write_task(task, max_task_bytes)
    _require(valid_id(SHA256, baseline) and valid_id(RUN_ID, controller["run_id"])
             and valid_id(SHA256, controller["receipt_sha256"]), "主控快照或基準無效，請重新準備快照")
    _require(isinstance(workers, (list, tuple)) and len(workers) == 2, "請指定剛好兩位 Worker", 2)
    workers = sorted((_worker(w, limits) for w in workers), key=lambda w: w["participant"])
    _require(tuple(w["participant"] for w in workers) == WORKERS, "請指定 worker-1 和 worker-2 各一位", 2)
    total = sum(w["max_rounds"] for w in workers)
    _require(total <= limits.max_dispatches, "總輪數超過派工上限，請減少輪數或調整本機設定", 16)
    team = dict(version=2, kind="team", task_id=task_id, task=task.decode("utf-8"), max_task_bytes=max_task_bytes,
                baseline=baseline, shared=_paths(shared, shared=True),
                controller=dict(run_id=controller["run_id"], receipt_sha256=controller["receipt_sha256"],
                                write_scope=_paths(controller["write_scope"])),
                workers=workers, integration_acceptance_plan=joint_service.normalize_plan(plan),
                integration_timeout_seconds=joint_service.INTEGRATION_TIMEOUT_SECONDS)
    if imports:
        _require(import_context.valid_metadata(imports), "匯入參考資料格式錯誤")
        team["imports"] = imports
    if not legacy and not any(w["depends"] for w in workers):
        team["parallel_rounds"] = True
    if acceptance_only:
        team["acceptance_only"] = _paths(acceptance_only)
    if notices:
        _require(isinstance(notices, list) and all(isinstance(n, str) and n.isprintable() and n for n in notices),
                 "團隊卡的提醒文字格式錯誤，請重新出卡")
        team["notices"] = notices
    paths = _all_paths(team)
    _require(len(dw._paths(paths)) == len(paths), "寫入或共用範圍重疊，請將每個檔案只指派一次", 2)
    for worker in workers:
        team_dev_tests.validate(worker, worker_paths(team), team["integration_acceptance_plan"])
    if acceptance_only:
        team["worker_baseline"] = collaboration._baseline(Path(repo).resolve(), worker_paths(team))
        check_private(team, repo)
    members = [team["controller"] | {"participant": "controller"}, *workers]
    try:
        jobs = tuple(team_graph.Job(m["participant"], m["participant"], team_graph.digest(m),
                                    tuple(m.get("depends", ())), tuple(m["write_scope"]),
                                    tuple(sorted(set(paths) - set(m["write_scope"])))) for m in members)
        team_graph.Plan("controller", WORKERS, jobs, baseline)
    except ValueError as exc:
        raise LedgerError(2, "相依有循環或路徑無效，請修正相依與檔案範圍") from exc
    _check_headroom(team)
    sizes = asdict(DeliveryLimits())
    policy = dict(kind="diff", core_version="directory-v1", limits=sizes, modules=[], module_roots=[])
    return dict(card_id=card_id, repo_root=repo, task_key=task_id, trigger_ids=["T5"], prepare_mode="explicit",
                allowed_templates=[DELEGATE_TEMPLATE], allowed_targets=[_target(w) for w in workers],
                max_dispatches=total, ttl_minutes=ttl,
                delivery_scope=dict(joint_task=team, policy=policy, limits=sizes))


def validate_team(content, limits):
    """Rebuild the full proposal before granting the Desktop multi-round exception."""
    try:
        team = content["delivery_scope"]["joint_task"]
        plan = [{k: test[k] for k in ("test_id", "argv", "cwd_relative")}
                for test in team["integration_acceptance_plan"]]
        expected = _team_card(content["card_id"], content["repo_root"], content["task_key"], content["ttl_minutes"],
                              team["task"].encode(), team["controller"], team["shared"], team["workers"],
                              team["baseline"], plan, limits, team["max_task_bytes"],
                              legacy="parallel_rounds" not in team, imports=team.get("imports"),
                              acceptance_only=team.get("acceptance_only", ()), notices=team.get("notices", ()))
        _require(dump(expected) == dump(content), "團隊卡與核准範圍不符，請重新出卡")
    except LedgerError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise LedgerError(10, "團隊卡格式不完整，請重新出卡") from exc


def unrelated_team_card(row, original_id):
    """Only a recognizable team card can be ignored during single-Worker recovery."""
    if digest(row["content_json"]) != row["content_sha256"]:
        return False
    card = json.loads(row["content_json"])
    joint = (card.get("delivery_scope") or {}).get("joint_task")
    if not (isinstance(joint, dict) and joint.get("version") == 2 and dump(card) == row["content_json"]
            and joint.get("task_id") == card.get("task_key") == row["task_key"]
            and card.get("card_id") == row["card_id"] and card.get("repo_root") == row["repo_root"]
            and joint.get("joint_card_id") != original_id):
        return False
    if joint.get("kind") == "team":
        return "joint_card_id" not in joint and isinstance(joint.get("workers"), list)
    return (joint.get("kind") in ("round", "integration") and valid_id(IDENTIFIER, joint.get("joint_card_id"))
            and valid_id(SHA256, joint.get("joint_card_sha256")))


def propose_team(ledger, *, controller, task_id, task, workers, integration_acceptance_plan,
                 shared=(), ttl_minutes=120, card_id=None, override_suggestion_limit=False,
                 max_task_bytes=collaboration._MAX_TASK_BYTES, manager=None, imports=None, acceptance_only=()):
    """Propose only. The caller displays delegate_card_text and uses the normal approve API."""
    _require(isinstance(controller, dw.SnapshotBinding), "請先準備主控快照", 2)
    receipt = dw._load(controller)[0]
    info = dict(run_id=controller.run_id, receipt_sha256=controller.receipt_sha256,
                write_scope=sorted(receipt["write_scope"]))
    card_id = card_id if card_id is not None else "team-" + uuid4().hex
    card = _team_card(card_id, path_identity(controller.repo), task_id, ttl_minutes, task, info, shared,
                      workers, receipt["source_manifest_sha256"], integration_acceptance_plan, ledger.limits,
                      max_task_bytes, imports=imports, acceptance_only=acceptance_only)
    from .acceptance_paths import check
    team = card["delivery_scope"]["joint_task"]
    paths = _all_paths(team)
    notices = check(team["integration_acceptance_plan"], set(paths) - set(read_only(team)), read_only(team),
                    lambda path: dw._read(controller.repo, path)).get("notices", [])
    if any(worker["adapter"] in WRITE_PROFILES for worker in team["workers"]):
        notices = [SHARED_QUOTA_NOTICE, *notices]
    if notices:
        # Frozen with the card, so every later view and approval shows the author the same words.
        team["notices"] = notices
    _require(receipt["write_scope"] == dict.fromkeys(info["write_scope"], "modify")
             and receipt["read_scope"] == sorted(set(paths) - set(info["write_scope"])),
             "主控只能修改負責的既有檔案，請將其餘任務檔案列為唯讀")
    _require(collaboration._baseline(controller.repo, paths) == receipt["source_manifest_sha256"],
             "共同基準已變更，請重新準備快照")
    for worker in team["workers"]:
        if worker["profile"] == PROPOSAL_PROFILE:
            proposal.check_card(controller.repo, worker_paths(team), worker["write_scope"], max_task_bytes,
                                who=worker["participant"])
    if imports and team.get("acceptance_only"):
        entries = []
        import_context.resolve(ledger.database, imports, entries=entries)
        protect(team, controller.repo, import_context.plain(entries), rounds=(controller.runs_root, ()))
    enabled = any(w.get("dev_tests") for w in card["delivery_scope"]["joint_task"]["workers"])
    if enabled:
        if manager is None:
            from .run_manager import RunManager
            manager = RunManager(ledger)
        team_dev_tests.check_environment(manager)
    with transaction(ledger.database) as db:
        if enabled:
            team_dev_tests.initialize(db)
        card_sha = ledger._insert_card(db, card, timestamp(ledger.clock()), override=override_suggestion_limit)
    return dict(card_id=card_id, card_sha256=card_sha)


def _parent(db, grant_id):
    _require(valid_id(IDENTIFIER, grant_id), "團隊授權代號無效，請指定團隊卡的授權")
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (grant_id,)).fetchone()
    _require(grant and grant["dispatch_scope_json"], "找不到團隊授權，請先核准團隊卡")
    scope, card = _approved_scope(db, grant)
    team = scope.get("delivery_scope", {}).get("joint_task") or {}
    via, evidence = grant["approved_via"], grant["approval_evidence"]
    _require(team.get("version") == 2 and team.get("kind") == "team"
             and card["card_id"] == grant["card_id"] and card["task_key"] == team["task_id"]
             and grant["used_dispatches"] == 0
             and ((via == "codex_prompt" and evidence == DESKTOP_APPROVAL_EVIDENCE)
                  or (via == "manual_cli" and evidence in (None, "interactive_terminal_confirmation")))
             and grant["expires_at"] == timestamp(datetime.fromisoformat(grant["approved_at"])
                                                  + timedelta(minutes=card["ttl_minutes"])),
             "團隊授權與原卡不符，請重新出卡")
    return dict(grant) | {"sha": scope["card_sha256"], "card": card, "team": team}


def _inactive(parent, now=None):
    if parent["status"] == "SUPERSEDED" or parent["superseded_by"]:
        return "superseded"
    if parent["status"] not in ("ACTIVE", "EXPIRED"):
        return "closed"
    if parent["status"] == "EXPIRED" or (now is not None and parent["expires_at"] <= now):
        return "expired"


def _origin_fields(parent, kind):
    team = parent["team"]
    baseline = team.get("worker_baseline", team["baseline"]) if kind == "round" else team["baseline"]
    return dict(version=2, task_id=team["task_id"], baseline=baseline, shared=team["shared"],
                joint_card_id=parent["card_id"], joint_card_sha256=parent["sha"],
                joint_grant_id=parent["grant_id"], **({"imports": team["imports"]} if "imports" in team else {}))


def require_origin(db, grant, *, completed_integration=False):
    """An inherited approval is valid only for this exact, single-use child."""
    scope, card = _approved_scope(db, grant)
    joint = scope.get("delivery_scope", {}).get("joint_task") or {}
    parent = _parent(db, joint.get("joint_grant_id"))
    inactive = _inactive(parent)
    if inactive and not (completed_integration and inactive == "expired" and joint.get("kind") == "integration"):
        raise LedgerError(12, REASONS[inactive])
    _require(joint.get("kind") in ("round", "integration")
             and joint.get("imports") == parent["team"].get("imports")
             and all(joint.get(k) == v for k, v in _origin_fields(parent, joint["kind"]).items())
             and grant["approval_evidence"] == "derived:" + parent["grant_id"]
             and grant["approved_via"] == parent["approved_via"]
             and grant["approved_at"] == parent["approved_at"]
             and grant["card_id"] == card["card_id"] and grant["max_dispatches"] == 1
             and grant["expires_at"] == parent["expires_at"] and grant["repo_root"] == parent["repo_root"],
             "衍生授權與團隊卡不符，請依原團隊授權重新出卡")
    return parent, card


def terminal_gate(events):
    """Team gates cannot be overridden. A pending check or renewable pass is not final."""
    if len(events) < 3 or events[-2]["kind"] != "check_started" or events[-1]["kind"] != "check_finished":
        return False
    check = events[-1]["payload"]
    return (check["checker_exited"] is True and check["result"]["verdict"] == "BLOCKED"
            and check["check_id"] == events[-2]["payload"]["check_id"]
            and check["predecessor_seq"] == events[-2]["seq"]
            and not any(e["kind"] in ("verified", "decision", "override") for e in events))


def _failed(db, run):
    # Reconciliation or a later check cannot make an earlier failure retryable.
    if db.execute("""SELECT 1 FROM run_events WHERE run_id=?
                     AND to_state IN ('SUBMISSION_UNKNOWN','TIMED_OUT','ABANDONED')""",
                  (run["run_id"],)).fetchone():
        return True
    if run["state"] == "FAILED" and run["state_reason"] == "no_change":
        row = db.execute("""SELECT detail_json FROM run_events WHERE run_id=? AND to_state='FAILED'
                            ORDER BY id DESC LIMIT 1""", (run["run_id"],)).fetchone()
        return not (row and run["delivery_id"] is None and run["exit_code"] == 0
                    and valid_id(SHA256, json.loads(row[0] or "{}").get("no_change_execution_sha256")))
    if run["state"] not in {"RESERVED", "PREPARED", "LAUNCHING", "RUNNING", "COLLECTING", "DELIVERED", "SUCCEEDED"}:
        return True
    if run["state"] in ("DELIVERED", "SUCCEEDED") and not run["delivery_id"]:
        return True
    ready = verified = False
    for event in db.execute("SELECT kind, payload_json FROM delivery_events WHERE delivery_id=?", (run["delivery_id"],)):
        if event["kind"] in ("invalidated", "discarded"):
            return True
        if event["kind"] == "check_finished":
            if json.loads(event["payload_json"])["result"]["verdict"] != "READY":
                return True
            ready = True
        if event["kind"] == "verified":
            verified = True
    return ((run["state"] in ("DELIVERED", "SUCCEEDED") and not ready)
            or (run["state"] == "SUCCEEDED" and not verified))


def enough_time(expires_at, now, timeout):
    return datetime.fromisoformat(expires_at) - datetime.fromisoformat(now) >= timedelta(seconds=timeout)


def _project(db, parent, now, *, verifying=None, completed_integration=False):
    """Read all charged Runs, omitting only the Run currently being verified."""
    team = parent["team"]
    workers = {w["participant"]: dict(used=0, latest=None, pending=False, confirmation=None)
               for w in team["workers"]}
    accepted_inputs, reviewed = {}, {}
    failed, integration = [], None
    blocked = False
    inactive_runs = inactive_team_reservations(db, now)
    reserved, ended = set(), {}
    rows = db.execute("""
        SELECT r.*, d.delivery_id, d.receipt_sha256, c.content_json, c.content_sha256, g.approval_evidence
        FROM grants g JOIN cards c USING(card_id) JOIN runs r USING(grant_id)
        LEFT JOIN deliveries d ON d.run_id=r.run_id
        WHERE (g.approval_evidence=? OR (c.repo_root=? AND c.task_key=?))
              AND r.dispatch_consumed=1 ORDER BY r.rowid
        """, ("derived:" + parent["grant_id"], parent["repo_root"], team["task_id"]))
    for row in rows:
        joint = json.loads(row["content_json"]).get("delivery_scope", {}).get("joint_task") or {}
        linked = joint.get("joint_grant_id") == parent["grant_id"]
        derived = row["approval_evidence"] == "derived:" + parent["grant_id"]
        if not linked and not derived:
            continue
        _require(linked and derived and digest(row["content_json"]) == row["content_sha256"],
                 "團隊紀錄不一致，請檢查原卡與 Run")
        if row["run_id"] in inactive_runs:
            continue
        if row["state"] in ("RESERVED", "PREPARED"):
            reserved.add(joint.get("participant", "integration"))
        if row["state"] == "COLLECTING":
            ended[row["run_id"]] = joint.get("participant")
        failure = _failed(db, row)
        if failure:
            failed.append(row["run_id"])
            if row["state"] == "DELIVERED" and row["delivery_id"]:
                blocked |= terminal_gate(delivery_ledger._events(db, row["delivery_id"]))
        if row["run_id"] == verifying:
            continue
        if joint["kind"] == "integration":
            integration = row["run_id"]
            continue
        role = joint["participant"]
        state = workers[role]
        state["used"] += 1
        if row["state"] == "SUCCEEDED" and not failure:
            state["latest"] = dict(participant=role, round=joint["round"], run_id=row["run_id"],
                                   receipt_sha256=row["receipt_sha256"])
            accepted_inputs[role] = joint["inputs"]
            reviewed.pop(role, None)
        elif not failure and row["state"] == "FAILED" and row["state_reason"] == "no_change" and state["latest"]:
            # _failed checked collection evidence. Bind the confirmation to this Run's snapshot.
            grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (row["grant_id"],)).fetchone()
            scope, _ = _approved_scope(db, grant)
            snapshot = scope["delivery_scope"]["snapshot"]
            _require(snapshot["run_id"] == row["run_id"] and scope["task_sha256"] == row["task_sha256"]
                     and valid_id(SHA256, snapshot["receipt_sha256"]),
                     "未改檔輪次的快照或任務不符，請核對該輪的授權與執行紀錄")
            reviewed[role] = joint["inputs"], dict(participant=role, round=joint["round"], run_id=row["run_id"],
                                                   snapshot_receipt_sha256=snapshot["receipt_sha256"])
        elif row["state"] != "FAILED" and not failure:
            state["pending"] = True

    inactive = _inactive(parent, now)
    if completed_integration and inactive == "expired" and parent["status"] in ("ACTIVE", "EXPIRED"):
        inactive = None
    stop = inactive or ("failed" if failed else None)
    if blocked and stop == "expired":
        stop = "failed"
    block = stop or ("integration_reserved" if integration else None)
    def waiting(role=None):
        # An exited Worker still holds its slot until it is collected. Only the wording differs.
        return "awaiting_collection" if role in ended.values() or (
            ended and not execution_busy(db, ignore={*inactive_runs, *ended})) else "busy"

    # With two Workers and no controller edges, every ancestor is a direct dependency.
    for spec in team["workers"]:
        role, deps = spec["participant"], spec["depends"]
        state = workers[role]
        state["remaining"] = spec["max_rounds"] - state["used"]
        state["inputs"] = [workers[p]["latest"] for p in sorted([*deps, role]) if workers[p]["latest"]]
        state["stale"] = bool(state["latest"] and any(workers[p]["latest"] not in accepted_inputs[role]
                                                       for p in deps))
        # Only cite a review if the original delivery alone would be stale.
        if state["stale"] and role in reviewed:
            inputs, confirmation = reviewed[role]
            if dump(inputs) == dump(state["inputs"]):
                state.update(stale=False, confirmation=confirmation)
        reason = block
        if not reason and not verifying and execution_busy(db, parent=parent, role=role, ignore=inactive_runs):
            reason = waiting(role)
        if not reason:
            if state["pending"]:
                reason = "pending"
            elif state["remaining"] <= 0:
                reason = "exhausted"
            elif any(workers[p]["pending"] for p in deps):
                reason = "dependency_pending"
            elif any(role in w["depends"] and workers[w["participant"]]["pending"] for w in team["workers"]):
                # Advancing this input would make the pending dependent impossible to verify.
                reason = "dependent_pending"
            elif any(not workers[p]["latest"] for p in deps):
                reason = "dependency_missing"
        if (not verifying and (not reason or (role in reserved and not stop))
                and not enough_time(parent["expires_at"], now, spec["timeout_seconds"])):
            reason = "insufficient_time"
        state.update(can_dispatch=reason is None, reason=reason)
    stale = [p for p in WORKERS if workers[p]["stale"]]
    reason = block
    if not reason and not verifying and execution_busy(db, ignore=inactive_runs):
        reason = waiting()
    if not reason:
        if any(s["pending"] for s in workers.values()):
            reason = "pending"
        elif stale:
            reason = "stale"
        elif not all(s["latest"] for s in workers.values()):
            reason = "missing"
    if (not verifying and (not reason or ("integration" in reserved and not stop))
            and not enough_time(parent["expires_at"], now, team["integration_timeout_seconds"])):
        reason = "insufficient_time"
    return dict(task_id=team["task_id"], expires_at=parent["expires_at"], workers=workers,
                stopped=stop is not None, stop_reason=stop, failed_runs=failed, stale=stale,
                integration_run_id=integration, can_integrate=reason is None, integration_reason=reason,
                confirmations=[workers[p]["confirmation"] for p in WORKERS if workers[p]["confirmation"]],
                integration_inputs=[s["latest"] for s in workers.values() if s["latest"]])


def team_status(ledger, team_grant_id):
    """Read-only, consistent even when another process is reserving a round."""
    with closing(connect_read_only(ledger.database)) as db:
        db.execute("BEGIN")
        parent = _parent(db, team_grant_id)
        state = _project(db, parent, timestamp(ledger.clock()))
        team_dev_tests.progress(db, parent["team"], state)
        return state


def _discussion(data):
    _require(data is None or (isinstance(data, dict) and set(data) == {"record_count", "max_bytes", "sha256"}
             and type(data["record_count"]) is int and data["record_count"] >= 0
             and type(data["max_bytes"]) is int and 0 <= data["max_bytes"] <= 32768
             and valid_id(SHA256, data["sha256"])),
             "請提供討論筆數、最多 32,768 位元組的上限和 SHA-256，或省略討論", 2)
    return data


def _section(metadata, data):
    if metadata is None:
        _require(data is None, "有討論內容時請一併提供討論筆數、位元組上限與雜湊", 2)
        return b""
    _require(isinstance(data, bytes) and 0 < len(data) <= metadata["max_bytes"]
             and sha256(data).hexdigest() == metadata["sha256"],
             "討論內容缺失、超過上限或雜湊不符，請重新產生討論段落", 2)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerError(2, "討論段落必須是 UTF-8，請重新產生") from exc
    return data


def discussion_budget(ledger, team_grant_id, *, participant, instructions=""):
    """Exact max_bytes for team_posts.render_discussion at the current round and inputs."""
    _require(participant in WORKERS, "請指定 worker-1 或 worker-2", 2)
    with closing(connect_read_only(ledger.database)) as db:
        db.execute("BEGIN")
        parent = _parent(db, team_grant_id)
        state = _project(db, parent, timestamp(ledger.clock()))["workers"][participant]
        if not state["can_dispatch"]:
            raise LedgerError(10, REASONS[state["reason"]])
        team = parent["team"]
        worker = next(w for w in team["workers"] if w["participant"] == participant)
        tests = team_dev_tests.results(db, worker, state["latest"], complete=True, output=True)
    fixed = _round_bytes(team, worker, state["used"] + 1, state["inputs"], _instructions(instructions), b"",
                         team_posts.feedback(tests))
    return team["max_task_bytes"] - len(fixed) - import_context.overhead(team)


def _expected(db, parent, status, card_id, snapshot, workspace, request, *, discussion_data=None, issued_sha=None):
    """Reconstruct every approved field. Only per-Run bindings come from the caller."""
    team, scope = parent["team"], parent["card"]["delivery_scope"]
    kind = request.get("kind")
    _require(kind in ("round", "integration") and valid_id(IDENTIFIER, card_id), "請使用有效的輪次卡或整合卡")
    _require(valid_id(RUN_ID, snapshot.run_id) and valid_id(SHA256, snapshot.receipt_sha256)
             and snapshot.run_id != team["controller"]["run_id"] and path_identity(snapshot.repo) == parent["repo_root"]
             and workspace["workspace_path"] == path_identity(snapshot.workspace),
             "快照與團隊專案或 Run 不符，請重新準備快照")
    joint = _origin_fields(parent, kind) | dict(kind=kind)
    task = None
    if kind == "round":
        role = request.get("participant")
        _require(role in WORKERS, "參與者不符，請指定 worker-1 或 worker-2")
        state = status["workers"][role]
        reason = state["reason"]
        if reason:
            raise LedgerError(12 if reason in ("expired", "closed", "insufficient_time") else 10,
                              role + " " + REASONS[reason])
        worker = next(w for w in team["workers"] if w["participant"] == role)
        joint.update(participant=role, round=state["used"] + 1, inputs=state["inputs"],
                     instructions=_instructions(request.get("instructions", "")),
                     discussion=_discussion(request.get("discussion")))
        tests = team_dev_tests.results(db, worker, state["latest"], complete=True, output=True)
        if issued_sha is not None and joint["discussion"] is not None:
            if tests and "dev_feedback" in request:  # Older issued cards included the actual output.
                joint["dev_feedback"] = request["dev_feedback"]
            # After issuance the saved card and Grant bind the digest, without storing discussion text.
            _require(valid_id(SHA256, issued_sha), "輪次任務雜湊無效，請重新出卡")
            task_sha = issued_sha
        else:
            section = _section(joint["discussion"], discussion_data)
            task = _round_task(team, worker, joint["round"], joint["inputs"], joint["instructions"], section, tests)
            protect(team, parent["repo_root"], joint["instructions"],
                    rounds=(snapshot.runs_root, status["integration_inputs"]))
            check_write_task(task, team["max_task_bytes"])
            task_sha = sha256(task).hexdigest()
        writes, plan, timeout = worker["write_scope"], [], worker["timeout_seconds"]
        target = _target(worker)
        profile = {k: worker[k] for k in ("profile", "cli_version") if k in worker}
    else:
        _require(discussion_data is None, "整合卡不能附加討論，請改由輪次卡提供", 2)
        reason = status["integration_reason"]
        if reason:
            raise LedgerError(12 if reason in ("expired", "closed", "insufficient_time") else 10,
                              ("、".join(status["stale"]) + " " if reason == "stale" else "") + REASONS[reason])
        for spec in team["workers"]:
            team_dev_tests.results(db, spec, status["workers"][spec["participant"]]["latest"], complete=True)
        review, path = request.get("integrated_review_sha256"), request.get("integrated_review_path")
        _require(valid_id(SHA256, review) and isinstance(path, str) and Path(path).is_absolute(),
                 "請提供整合候選的封存收據雜湊與絕對路徑")
        joint.update(integrated=True, inputs=status["integration_inputs"], confirmations=status["confirmations"],
                     integrated_task_sha256=digest(team["task"]),
                     integrated_review_sha256=review, integrated_review_path=path)
        task_sha = sha256(joint_service._integration_task(team["task_id"], review)).hexdigest()
        writes = sorted(set(_all_paths(team)) - set(read_only(team)))
        plan, timeout = team["integration_acceptance_plan"], team["integration_timeout_seconds"]
        target, profile = dict(joint_service.INTEGRATOR), {"profile": "offline-fake-v1"}
    visible = worker_paths(team) if kind == "round" else _all_paths(team)
    delivery = dict(workspace_format="directory-v1", snapshot=collaboration._snapshot_dict(snapshot),
                    write_scope=dict.fromkeys(writes, "modify"), read_scope=sorted(set(visible) - set(writes)),
                    policy=scope["policy"], limits=scope["limits"], acceptance_plan=plan, joint_task=joint, **profile)
    return dict(card_id=card_id, repo_root=parent["repo_root"], task_key=team["task_id"], trigger_ids=["T5"],
                prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE], allowed_targets=[target],
                max_dispatches=1, ttl_minutes=parent["card"]["ttl_minutes"], timeout_seconds=timeout,
                delivery_scope=delivery, task_sha256=task_sha, **workspace), task


def _binding(scope):
    raw = scope["snapshot"]
    return dw.SnapshotBinding(**{k: Path(v) if k in {"repo", "worktree_root", "runs_root"} else v
                                 for k, v in raw.items()})


def _different_field(actual, expected):
    """Name the first differing approved field, without echoing caller-supplied values."""
    for key, value in expected.items():
        if key not in actual:
            return key
        if dump(actual[key]) != dump(value):
            if isinstance(value, dict) and isinstance(actual[key], dict):
                return _different_field(actual[key], value)
            return key
    return "額外欄位"


def _check_card(db, parent, card, now, *, verifying=None, receipt=None, discussion_data=None,
                completed_integration=False):
    scope = card["delivery_scope"]
    snapshot = _binding(scope)
    status = _project(db, parent, now, verifying=verifying, completed_integration=completed_integration)
    workspace = {k: card[k] for k in ("workspace_path", "workspace_identity")}
    expected, task = _expected(db, parent, status, card["card_id"], snapshot, workspace, scope["joint_task"],
                               discussion_data=discussion_data, issued_sha=card["task_sha256"] if receipt is None else None)
    if dump(card) != dump(expected):
        field = _different_field(card, expected)
        raise LedgerError(10, f"衍生卡的 {field} 不符，請依團隊卡與最新已驗收成果重新出卡")
    if receipt is not None:
        _require(receipt["source_manifest_sha256"] == scope["joint_task"]["baseline"]
                 and scope["read_scope"] == receipt["read_scope"] and scope["write_scope"] == receipt["write_scope"]
                 and workspace == workspace_binding(snapshot.workspace),
                 "快照的基準或讀寫範圍不符，請依團隊卡重新準備快照")
        joint = scope["joint_task"]
        sources = joint["inputs"] if joint["kind"] == "round" else []
        _require(dump(receipt.get("overlay_sources", [])) == dump(sources),
                 "輪次快照的疊加來源必須與 inputs 一致，整合快照不得疊加成果")
    if verifying is None:
        _require(not db.execute("SELECT 1 FROM runs WHERE run_id=?", (snapshot.run_id,)).fetchone(),
                 "快照 Run 已用過，請準備新的快照")
    return task


def issue_derived(ledger, card, *, discussion_data=None):
    """Check a complete draft and issue its inherited grant atomically, without an approval event."""
    try:
        card = json.loads(dump(card))
        scope = card["delivery_scope"]
        snapshot = _binding(scope)
        _require(snapshot.runs_root == ledger.database.parent / "runs", "快照控制目錄不符，請使用本帳本的 runs 目錄")
        receipt = dw.check_snapshot(snapshot)
        with transaction(ledger.database) as db:
            now = timestamp(ledger.clock())
            parent = _parent(db, scope["joint_task"]["joint_grant_id"])
            task = _check_card(db, parent, card, now, receipt=receipt, discussion_data=discussion_data)
            if scope["profile"] == PROPOSAL_PROFILE:
                proposal.check_binding(card)
                # Accepted rounds can grow the files. Refuse before a card exists, not at dispatch.
                proposal.check_size(len(proposal.snapshot_prompt(task, snapshot, posts=True))
                                    + import_context.overhead(parent["team"]))
            card_sha = ledger._insert_card(db, card, now, derived=True)
            grant_id = uuid4().hex
            db.execute("""INSERT INTO grants
                          (grant_id,card_id,repo_root,status,approved_at,approved_via,approval_evidence,
                           expires_at,allowed_templates,allowed_targets,max_dispatches,dispatch_scope_json)
                          VALUES (?,?,?,'ACTIVE',?,?,?,?,?,?,1,?)""",
                       (grant_id, card["card_id"], parent["repo_root"], parent["approved_at"],
                        parent["approved_via"], "derived:" + parent["grant_id"], parent["expires_at"],
                        dump(card["allowed_templates"]), dump(card["allowed_targets"]), dump(bound_scope(card, card_sha))))
            result = dict(card_id=card["card_id"], card_sha256=card_sha, grant_id=grant_id)
            if task is not None:
                result["task"] = task
            return result
    except LedgerError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise LedgerError(10, "衍生卡或快照格式無效，請依團隊卡重新準備") from exc


def _draft(ledger, team_grant_id, snapshot, request, inputs, *, discussion_data=None):
    _require(isinstance(snapshot, dw.SnapshotBinding), "請先準備這次 Run 的快照", 2)
    with closing(connect_read_only(ledger.database)) as db:
        db.execute("BEGIN")
        parent = _parent(db, team_grant_id)
        status = _project(db, parent, timestamp(ledger.clock()))
        card, _ = _expected(db, parent, status, request["kind"] + "-" + uuid4().hex,
                            snapshot, workspace_binding(snapshot.workspace), request, discussion_data=discussion_data)
    if inputs is not None:
        card["delivery_scope"]["joint_task"]["inputs"] = inputs
    return card


def derive_round(ledger, team_grant_id, *, participant, snapshot, instructions="", discussion=None,
                 discussion_data=None, inputs=None):
    """Dispatch the returned task bytes unchanged. Pass inputs from team_status to detect intervening changes."""
    request = dict(kind="round", participant=participant, discussion=discussion, instructions=instructions)
    draft = _draft(ledger, team_grant_id, snapshot, request, inputs, discussion_data=discussion_data)
    return issue_derived(ledger, draft, discussion_data=discussion_data)


def derive_integration(ledger, team_grant_id, *, snapshot, integrated_review_sha256, integrated_review_path,
                       inputs=None, confirmations=None):
    """Pass both integration_inputs and confirmations from the status used to build the review."""
    request = dict(kind="integration", integrated_review_sha256=integrated_review_sha256,
                   integrated_review_path=str(integrated_review_path))
    card = _draft(ledger, team_grant_id, snapshot, request, inputs)
    if confirmations is not None:
        card["delivery_scope"]["joint_task"]["confirmations"] = confirmations
    return issue_derived(ledger, card)


def check_reservation(db, grant, now, run_id, workspace_kind, adapter, model, effort):
    parent, card = require_origin(db, grant)
    _require(card["delivery_scope"]["snapshot"]["run_id"] == run_id and workspace_kind == "disposable_worktree"
             and card["allowed_targets"] == [dict(adapter=adapter, model=model, effort_max=effort)],
             "Run、模型或思考程度與衍生卡不符，請依卡片派工")
    _check_card(db, parent, card, now)


def launch_failure(db, grant, now):
    """Check a reserved child under the launch lock. Its own debit is already counted."""
    parent = _parent(db, grant["approval_evidence"].removeprefix("derived:"))
    reason = _project(db, parent, now)["stop_reason"] or _inactive(grant, now)
    if not reason:
        _, card = require_origin(db, grant)
        if card["delivery_scope"]["joint_task"]["kind"] == "round":
            try:
                private_inputs(parent["team"], parent["repo_root"])
            except LedgerError as exc:
                # The waiting launcher has not received input. Record a denial before refunding.
                return exc
        if not enough_time(parent["expires_at"], now, card["timeout_seconds"]):
            reason = "insufficient_time"
    if reason:
        return LedgerError(10 if reason == "failed" else 12, REASONS[reason])


def verify_run(db, run, sealed, now, *, completed_integration=False, rejecting=False):
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
    allow_expired = completed_integration or rejecting
    parent, card = require_origin(db, grant, completed_integration=allow_expired)
    scope = card["delivery_scope"]
    if scope["joint_task"]["kind"] == "round":
        private_inputs(parent["team"], parent["repo_root"])
    if rejecting:
        _require(scope["joint_task"]["kind"] == "integration", "只有團隊整合交付可由作者拒絕")
    if completed_integration:
        # A prior pass must still have occurred under the original approval.
        first = db.execute("""SELECT e.ts FROM deliveries d JOIN delivery_events e USING(delivery_id)
                              WHERE d.run_id=? AND d.receipt_sha256=? AND e.kind='verified'
                              ORDER BY e.seq LIMIT 1""", (run["run_id"], sealed["receipt_sha256"])).fetchone()
        _require(scope["joint_task"]["kind"] == "integration" and first and first[0] < parent["expires_at"]
                 and parent["status"] in ("ACTIVE", "EXPIRED") and not parent["superseded_by"],
                 "只有原團隊授權期限內已通過驗收的整合交付可繼續", 12)
    _require(sealed["source_manifest_sha256"] == scope["joint_task"]["baseline"]
             and sealed["policy_sha256"] == dw._digest(scope["policy"])
             and sealed["modules"] == scope["policy"]["modules"]
             and sealed["permission_profile_sha256"] == dw._digest(scope["profile"]),
             "交付基準、檢查政策或權限設定與團隊卡不符，請檢查封存收據")
    _require(grant["status"] == "EXHAUSTED" and grant["used_dispatches"] == 1 and not grant["superseded_by"]
             and run["dispatch_consumed"] and run["state"] == ("SUCCEEDED" if completed_integration else "DELIVERED")
             and run["template"] == DELEGATE_TEMPLATE
             and run["workspace_kind"] == "disposable_worktree" and run["repo_root"] == parent["repo_root"]
             and run["workspace_path"] == card["workspace_path"] and run["task_sha256"] == card["task_sha256"]
             and run["cli_version"] == card["delivery_scope"].get("cli_version")
             and run["run_id"] == card["delivery_scope"]["snapshot"]["run_id"]
             and card["allowed_targets"] == [dict(adapter=run["adapter"], model=run["model_requested"],
                                                  effort_max=run["effort_requested"])],
             "Run 與團隊衍生授權不符，請檢查該次派工與交付紀錄")
    _check_card(db, parent, card, now, verifying=run["run_id"], completed_integration=allow_expired)
    return parent, card
