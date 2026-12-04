"""Traditional Chinese consent text for explicit implementation requests."""

ACTIONS = {"create": "新增", "modify": "修改", "delete": "刪除"}
LIMITS = {
    "max_changed_paths": "個變更檔案",
    "max_changed_lines": "行新增與刪除合計",
    "max_after_file_bytes": "位元組每檔",
    "max_after_total_bytes": "位元組變更檔案合計",
    "max_patch_bytes": "位元組修補檔",
}


def delegate_card_text(card):
    scope = card["delivery_scope"]
    target = card["allowed_targets"][0]
    files = "、".join(f"{ACTIONS[action]} {path}" for path, action in sorted(scope["write_scope"].items()))
    context = "、".join(sorted(set(scope["read_scope"]) - scope["write_scope"].keys()))
    limits = "、".join(f"{scope['limits'][key]:,} {label}" for key, label in LIMITS.items())
    modules = "、".join(module["name"] for module in scope["policy"]["modules"])
    analysis = f"外掛程式分析（{modules}）" if modules else "未做外掛程式分析"
    return "\n".join([
        "【zMAHarness 委派實作】",
        "【觸發原因】T5 · 使用者明確要求",
        f"【寫入檔案】{files}",
        f"【唯讀檔案】{context or '無'}",
        f"【規模上限】{limits}",
        f"【檢查政策】核心檢查。{analysis}",
        f"【模型】{target['model']}",
        f"【Claude CLI 版本】{scope.get('cli_version', '不適用')}",
        "【授權限制】僅派工 1 次",
        "Worker 只能讀寫這些檔案，不能執行指令或連網；測試由主控跑",
    ])
