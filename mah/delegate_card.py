"""Traditional Chinese consent text for delegated implementation."""
import json

from .adapters.registry import PROPOSAL_PROFILE
from .ledger import check_card_task
from .proposal import RECIPIENTS

LOCAL_ACCEPTANCE_NOTICE = "測試在你的電腦上執行，沒有隔離"
SHARED_QUOTA_NOTICE = "【共用額度】主控如果用同一家服務，額度也會共用"
ACTIONS = {"create": "新增", "modify": "修改", "delete": "刪除"}
LIMITS = {
    "max_changed_paths": "個變更檔案",
    "max_changed_lines": "行新增與刪除合計",
    "max_after_file_bytes": "位元組每檔",
    "max_after_total_bytes": "位元組變更檔案合計",
    "max_patch_bytes": "位元組修補檔",
}


def _acceptance_line(plan):
    commands = "；".join(f"{t['test_id']}（工作目錄 {t['cwd_relative']}）{json.dumps(t['argv'], ensure_ascii=False)}"
                        for t in plan)
    if not commands:
        return "【整合後獨立驗收】未設定"
    return f"【整合後獨立驗收】{commands}　{LOCAL_ACCEPTANCE_NOTICE}"


def _proposal_line(adapter):
    return (f"【提案式 Worker】只收到卡上列出的檔案內容，沒有工具，不能執行指令。修改由 mah 檢查後套用，有一筆不合格就整輪不採用。"
            f"任務和檔案內容會送到 {RECIPIENTS[adapter]}")


def _team_card_text(card, joint, limits, analysis):
    if joint["kind"] != "team":
        action = (f"{joint['participant']} 第 {joint['round']} 輪" if joint["kind"] == "round"
                  else "本機整合")
        lines = [
            f"【zMAHarness 團隊衍生卡】{joint['task_id']} · {action}",
            f"【授權來源】沿用團隊卡 {joint['joint_card_id']} 的授權 {joint['joint_grant_id']}，無需再次核准",
        ]
        plan = card["delivery_scope"].get("acceptance_plan")
        if joint["kind"] == "integration" and plan:
            lines.append(_acceptance_line(plan))
        return "\n".join(lines)

    from .team_plan import parallel_rounds

    workers = joint["workers"]
    controller = joint["controller"]["write_scope"]
    paths = set(controller).union(joint["shared"], *(w["write_scope"] for w in workers))
    rounds = sum(w["max_rounds"] for w in workers)
    budgets = [w["max_rounds"] * w["timeout_seconds"] for w in workers]
    seconds = sum(budgets)
    integration = joint["integration_timeout_seconds"]
    parallel = parallel_rounds(joint)
    if parallel:
        limit = (f"【派工上限】兩位 Worker 可以同時執行，每人一次一輪，合計最多 {rounds} 次。"
                 f"兩位同時開始且各輪緊接執行時，Worker 最長 {max(budgets)} 秒，"
                 f"含本機整合最長 {max(budgets) + integration} 秒。"
                 f"依序執行含整合最長 {seconds + integration} 秒。以上不含準備與收件等待，仍受授權期限限制。")
    else:
        limit = (f"【派工上限】依序派工，合計最多 {rounds} 次。Worker 最長共 {seconds} 秒，"
                 f"含本機整合最長 {seconds + integration} 秒")
    cost = "事前未知，依 CLI 回報。"
    if workers[0]["adapter"] == workers[1]["adapter"]:
        cost += "兩位 Worker 使用同一家服務時，額度可能共用。"
        if parallel:
            cost += "若使用同一帳號，同時執行會一起消耗額度。"
    if any(w.get("profile") == PROPOSAL_PROFILE for w in workers):
        cost += "Codex 不回報費用，報告會寫未知。"
    lines = [
        "【zMAHarness 共同開發團隊卡】",
        f"【專案】{card['repo_root']}",
        f"【任務】{joint['task_id']} · {joint['task']}",
        f"【有效期限】核准後有效 {card['ttl_minutes']} 分鐘",
        f"【主控負責】{'、'.join(controller)}",
    ]
    if joint.get("acceptance_only"):
        lines.append("【僅供獨立驗收，Worker 看不到】" + "、".join(joint["acceptance_only"]))
    common = paths.difference(*(w["write_scope"] for w in workers))
    lines.append("【兩位 Worker 共同唯讀】" + ("、".join(sorted(common)) or "無"))
    for worker in workers:
        depends = "、".join(worker["depends"])
        wait = f"須等 {depends} 的成果通過驗收" if depends else "不必等其他人"
        readonly = sorted(paths.difference(common, worker["write_scope"]))
        lines.extend([
            f"【{worker['participant']}】{worker['adapter']} · 模型 {worker['model']} · 思考程度 {worker['effort']}"
            f" · CLI 版本 {worker.get('cli_version', '不適用（離線替身）')}",
            f"負責修改　{'、'.join(worker['write_scope'])}",
            f"另可讀不可改　{'、'.join(readonly) or '無'}",
            f"{wait}，最多 {worker['max_rounds']} 輪，單輪逾時 {worker['timeout_seconds']} 秒",
        ])
        if worker.get("profile") == PROPOSAL_PROFILE:
            lines.append(_proposal_line(worker["adapter"]))
        if worker.get("dev_tests"):
            lines.append("開發自測　在隔離容器執行，結果不算驗收。每項最多 60 秒，收件可能超過 5 分鐘。")
            for test in worker["dev_tests"]:
                note = "（測試檔由這位 Worker 修改）" if test["path"] in worker["write_scope"] else ""
                if "start_round" in test:
                    note += f"（第 {test['start_round']} 輪起才跑）"
                lines.append(f"  • {test['test_id']}　{test['path']}{note}")
    return "\n".join(lines + [
        limit,
        f"【費用】{cost}",
        "【權限】Worker 只能修改自己負責的既有檔案，不能新增或刪除檔案、執行指令或連網",
        f"【規模上限】{limits}",
        f"【檢查政策】核心檢查。{analysis}",
        "【每輪指示】主控每一輪可以附上指示和討論，但不能改變任務原文、檔案範圍和輪數。",
        "【核准後】每一輪派工和整合都不再詢問。一輪失敗，整個團隊就停下，不會自動重試",
        "【仍由你決定】釐清有歧義的需求、變更範圍、最後是否採納並套用。未經你同意不會寫回專案",
        f"【整合】由 mah 在本機執行一次，最長 {integration} 秒，不送任何模型",
        _acceptance_line(joint["integration_acceptance_plan"]),
        *joint.get("notices", ()),
    ])


def _joint_card_text(card, scope, target, limits, analysis):
    joint = scope["joint_task"]
    integrated = joint.get("integrated") is True
    plan = scope["acceptance_plan"] if integrated else joint.get("integration_acceptance_plan", ())
    lines = [
        "【zMAHarness 共同開發整合卡】" if integrated else "【zMAHarness 共同開發】",
        f"【專案】{card['repo_root']}",
        f"【任務】{joint['task_id']}" + (f" · {joint['task']}" if "task" in joint else ""),
        f"【有效期限】核准後有效 {card['ttl_minutes']} 分鐘",
        f"【主控負責】{'、'.join(joint['controller']['write_scope'])}",
        f"【Worker 負責】{'、'.join(joint['worker']['write_scope'])}",
        f"【共用唯讀】{'、'.join(joint['shared']) or '無'}",
        f"【規模上限】{limits}",
        f"【檢查政策】核心檢查。{analysis}",
    ]
    if integrated:
        lines.extend([f"【整合逾時】{card['timeout_seconds']} 秒", "【授權限制】僅在本機整合 1 次，不重派 Worker"])
        if "integration" in joint:
            lines.append(f"【授權來源】沿用原卡 {joint['joint_card_id']} 的授權 {joint['joint_grant_id']}，無需再次核准")
    else:
        context = sorted(set(scope["read_scope"]) - scope["write_scope"].keys())
        proposal = scope.get("profile") == PROPOSAL_PROFILE
        lines.extend([
            f"【Worker】{target['adapter']} / {target['model']} / {target['effort_max']}",
            f"【{'Codex' if proposal else 'Claude'} CLI 版本】{scope.get('cli_version', '不適用')}",
            *([_proposal_line(target["adapter"])] if proposal else []),
            f"【Worker 逾時】{card['timeout_seconds']} 秒",
            f"【Worker 可讀不可改】{'、'.join(context) or '無'}",
            "【授權限制】僅派工 1 次，Worker 只能修改自己負責的檔案，不能執行指令或連網",
        ])
    integration = "【整合】由 mah 本機確定性整合，不送任何模型"
    if "integration" in joint:
        integration = f"【整合】整合由 mah 在本機執行一次，最長 {joint['integration']['timeout_seconds']} 秒，不送任何模型"
        if not integrated:
            integration += "。包含在這次核准內，不會再問一次"
    return "\n".join(lines + [
        integration,
        _acceptance_line(plan),
        *joint.get("notices", ()),
        "【最後決定】驗收後出一份報告，由你一次決定「採納並套用」或拒絕。沒有你的決定不會寫回",
    ])


def delegate_card_text(card, *, database=None):
    return delegate_card_view(card, database)["card_text"]


def delegate_card_view(card, database):
    check_card_task(card)
    text = _card_body(card)
    joint = card["delivery_scope"].get("joint_task", {})
    references = {}
    if "imports" in joint:
        from .import_context import display, summary
        references = (display(database, joint, full=True) if database is not None
                      else dict(reference_text=summary(joint["imports"])))
        text += "\n\n" + references["reference_text"]
    if joint.get("version") == 1 and "task" not in joint and not joint.get("integrated"):
        # Kept outside card_text: an earlier card is shown exactly as it was issued.
        references["task_notice"] = ("提示　這張卡由舊版建立，沒有保存任務原文。原文在出卡時的任務檔，核准前請先看過。"
                                     f"任務檔 SHA-256 {card.get('task_sha256', '未知')}")
    return dict(card_text=text, **references)


def _card_body(card):
    scope = card["delivery_scope"]
    limits = "、".join(f"{scope['limits'][key]:,} {label}" for key, label in LIMITS.items())
    modules = "、".join(module["name"] for module in scope["policy"]["modules"])
    analysis = f"外掛程式分析（{modules}）" if modules else "未做外掛程式分析"
    if scope.get("joint_task", {}).get("version") == 2:
        return _team_card_text(card, scope["joint_task"], limits, analysis)
    target = card["allowed_targets"][0]
    files = "、".join(f"{ACTIONS[action]} {path}" for path, action in sorted(scope["write_scope"].items()))
    context = "、".join(sorted(set(scope["read_scope"]) - scope["write_scope"].keys()))
    if "joint_task" in scope:
        return _joint_card_text(card, scope, target, limits, analysis)
    model = f"【模型】{target['model']}"
    trigger = "T5 · 使用者明確要求"
    if card["trigger_ids"] == ["T4"]:
        snapshot = card["trigger_evidence"]["snapshot"]
        trigger = (f"T4 · 主控額度吃緊（Codex 已用 {snapshot['used_percent']}%，"
                   f"視窗 {snapshot['window']}，快照時間 {snapshot['fetched_at']}）")
    elif card.get("controller") == "claude":
        trigger += "\n【額度與視角】同家族、同額度池，不省主控額度、沒有異質視角"
    return "\n".join([
        "【zMAHarness 委派實作】",
        f"【觸發原因】{trigger}",
        f"【寫入檔案】{files}",
        f"【唯讀檔案】{context or '無'}",
        f"【規模上限】{limits}",
        f"【檢查政策】核心檢查。{analysis}",
        model,
        f"【Claude CLI 版本】{scope.get('cli_version', '不適用')}",
        "【授權限制】僅派工 1 次",
        "Worker 只能讀寫這些檔案，不能執行指令或連網；測試由主控跑",
    ])
