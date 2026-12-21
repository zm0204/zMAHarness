"""Traditional Chinese consent text for delegated implementation."""
import json

ACTIONS = {"create": "新增", "modify": "修改", "delete": "刪除"}
LIMITS = {
    "max_changed_paths": "個變更檔案",
    "max_changed_lines": "行新增與刪除合計",
    "max_after_file_bytes": "位元組每檔",
    "max_after_total_bytes": "位元組變更檔案合計",
    "max_patch_bytes": "位元組修補檔",
}


def _joint_card_text(card, scope, target, limits, analysis):
    joint = scope["joint_task"]
    integrated = joint.get("integrated") is True
    plan = scope["acceptance_plan"] if integrated else joint.get("integration_acceptance_plan", ())
    tests = "；".join(f"{t['test_id']}（工作目錄 {t['cwd_relative']}）{json.dumps(t['argv'], ensure_ascii=False)}"
                     for t in plan)
    lines = [
        "【zMAHarness 共同開發整合卡】" if integrated else "【zMAHarness 共同開發】",
        f"【專案】{card['repo_root']}",
        f"【任務】{joint['task_id']}",
        f"【有效期限】核准後有效 {card['ttl_minutes']} 分鐘",
        f"【主控負責】{'、'.join(joint['controller']['write_scope'])}",
        f"【Worker 負責】{'、'.join(joint['worker']['write_scope'])}",
        f"【共用唯讀】{'、'.join(joint['shared']) or '無'}",
        f"【規模上限】{limits}",
        f"【檢查政策】核心檢查。{analysis}",
    ]
    if integrated:
        lines.extend([f"【整合逾時】{card['timeout_seconds']} 秒", "【授權限制】僅在本機整合 1 次，不重派 Worker"])
    else:
        context = sorted(set(scope["read_scope"]) - scope["write_scope"].keys())
        lines.extend([
            f"【Worker】{target['adapter']} / {target['model']} / {target['effort_max']}",
            f"【Claude CLI 版本】{scope.get('cli_version', '不適用')}",
            f"【Worker 逾時】{card['timeout_seconds']} 秒",
            f"【Worker 可讀不可改】{'、'.join(context) or '無'}",
            "【授權限制】僅派工 1 次，Worker 只能修改自己負責的檔案，不能執行指令或連網",
        ])
    return "\n".join(lines + [
        "【整合】由 mah 本機確定性整合，不送任何模型",
        f"【整合後獨立驗收】{tests or '未設定'}",
        "【最後決定】驗收後出一份報告，由你一次決定「採納並套用」或拒絕。沒有你的決定不會寫回",
    ])


def delegate_card_text(card):
    scope = card["delivery_scope"]
    target = card["allowed_targets"][0]
    files = "、".join(f"{ACTIONS[action]} {path}" for path, action in sorted(scope["write_scope"].items()))
    context = "、".join(sorted(set(scope["read_scope"]) - scope["write_scope"].keys()))
    limits = "、".join(f"{scope['limits'][key]:,} {label}" for key, label in LIMITS.items())
    modules = "、".join(module["name"] for module in scope["policy"]["modules"])
    analysis = f"外掛程式分析（{modules}）" if modules else "未做外掛程式分析"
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
