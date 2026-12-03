# Phase 5b C1：純目錄快照交接

日期：2026-12-03（台灣）。來源：頻道主本輪明確指派；只實作 C1，不接 Adapter、帳本 schema 或 CLI。

## 基準與已決範圍

- 公開程式基準：`a69012e732a8548be988905df874511624ee6882`。
- main 已依指示 fast-forward，原 `agy-worktree-lockdown` 分支保留；main CI：`47041078895`，success。
- 私有規格庫另行 clone 至工作區同層 `zMAHarness-plans-c1`，基準 `b2bfb43f13ea1f10f3d35facce596436804eb8ff`。
- 依 `spec-5b-delivery-core.md` §2、§7.1 Snapshot 組及優先裁定 §9.1／§9.3／§9.4。
- 沒有 `source.guard.json`、沒有全 repo bytes 掃描、沒有 ADS 列舉、沒有晚置換 handle 防護；這些依 §9.1 刪減／延後。
- 保留 symlink、junction、所有 reparse point、hardlink、`.git`／短名別名拒絕；收集目錄不使用 Git ignore。
- 固定預算最多 10,000 選中路徑、工作區內容 100 MiB、單檔 1 MiB；可縮小，不可放大。

## API 與格式

`prepare_snapshot(repo, run_id, read_scope, write_scope, limits=None, *, worktree_root, runs_root, excluded=())`

- 兩個根路徑由可信呼叫端明確提供，彼此不得包含，且不得位於任何 Git 工作樹。先逐層拒絕連結，再正規化 Windows 8.3 短名；相對檔名維持原樣。
- `read_scope` 是具名檔案清單，排序去重；`write_scope` 是 `[{"path":"src/a.py","action":"modify"}]`，action 僅 create／modify／delete，每一路徑一次。
- `expand_read_scope(repo)` 回傳 HEAD／index 聯集的 `(read_scope, excluded)`；只展開 tracked 檔，未追蹤檔必須具名。把 excluded 傳入 prepare，會存入 source manifest。
- `SnapshotLimits` 可調低預算；選中檔的歷史 HEAD／index blob 也受單檔上限約束。
- `SnapshotBinding` 綁定來源、兩個根路徑、run_id 與收據實際 bytes 的 SHA-256；應保存在可信控制區。
- Worker 路徑：`worktree_root/<run_id>/`，只有原始文字 bytes 及必要父目錄。
- 控制區：`runs_root/<run_id>/snapshot/`，含 `base/` bytes、`source.manifest.json`、`base.manifest.json`、`snapshot.receipt.json`。
- 維持 `workspace_kind=disposable_worktree`，收據必填 `workspace_format=directory-v1`。沒有 Git worktree／commit／branch 副作用。
- 所有 JSON 為 UTF-8、無 BOM、無末尾 LF、固定排序與分隔符；讀入拒絕重複 key、非有限值與非 canonical bytes。
- base manifest 固定只有 `files -> {sha256,bytes,lines}`，mode map 獨立放收據。
- source manifest 分記選中檔 HEAD／index blob OID、SHA-256、bytes、mode 與 worktree 指紋；不複製歷史 blob。
- HEAD 綁 commit OID 及 tree OID；index tree 指紋為排序後 stage-0 路徑／mode／OID 映射的 canonical SHA-256，不呼叫可能寫 objects 的 `write-tree`。
- 另綁選中檔祖先 `.gitignore`、`info/exclude` 及生效的全域 exclude 檔內容指紋，沒有掃描其他 ignored 檔或 git-dir。
- `check_snapshot(binding)` 用於啟動前，重驗收據、來源、Worker/base bytes 與 Linux mode。
- `check_source(binding)` 供後續 C2／C5 export／verify 使用，重算選中 bytes、HEAD/index tree 與 ignore 規則，漂移即拒絕 stale。
- `inventory(root, limits=None)` 完整列舉含 hidden／ignored 的內容，拒絕額外空目錄、敏感設定、連結、碰撞及超限。

## 清理邊界

`cleanup_snapshot` 是 C1 的獨立檔案系統 primitive，預設 dry-run。C5 接線時必須提供真正 Run／程序樹觀測結果；這些參數不是 Worker 自報證據。

- 必須過保留期、程序樹已空、終態且沒有待驗收／進行中 check／隔離診斷。
- DELIVERED、SUCCEEDED+PENDING 與程序不明一律保留。
- apply 重驗收據、預期 run 路徑、根目錄 identity、祖先及完整 inventory，再逐檔拒絕連結刪除；允許中斷刪除留下的空目錄，已移除工作區可安全重入。
- 不呼叫 Git 清理命令、不寫帳本事件，保留控制區證據給既有 Run 留存流程處理。
- 準備中斷的 `.pending` 目錄保留診斷，不把沒有正式收據的陌生目錄當作 orphan 自動刪除。

## 測試方法清單（31 項）

1. `test_dirty_head_index_worktree_bytes_and_source_unchanged`
2. `test_named_untracked_and_deleted_tracked_files`
3. `test_scope_actions_and_duplicate_actions`
4. `test_deduplicate_read_scope_and_sort`
5. `test_chinese_spaces_bom_crlf_and_line_counts`
6. `test_excluded_ignored_tracked_secrets_and_ai_configuration`
7. `test_utf8_nul_lfs_and_content_secrets`
8. `test_unsafe_paths`
9. `test_case_unicode_and_file_directory_collisions`
10. `test_index_conflicts_intent_to_add_hidden_and_sparse`
11. `test_git_link_and_submodule_modes`
12. `test_source_byte_head_and_index_drift_are_stale`
13. `test_selected_create_existence_drift`
14. `test_workspace_and_base_tamper`
15. `test_manifest_receipt_tamper_and_strict_json`
16. `test_budgets_equal_and_one_over`
17. `test_inventory_includes_hidden_ignored_and_refuses_extra_empty_dirs`
18. `test_incomplete_inventory_is_rejected`
19. `test_hardlinks_source_and_worker_rejected`
20. `test_symlinks_at_root_and_depth_rejected_without_skips`
21. `test_junctions_at_source_root_and_depth_and_cleanup`
22. `test_git_metadata_nested_repo_and_storage_boundaries`
23. `test_source_change_during_copy_prevents_receipt_publication`
24. `test_cleanup_retention_dry_run_and_no_git_commands`
25. `test_workspace_identity_and_binding_paths`
26. `test_inherited_git_environment_is_cleared_and_filters_hooks_not_run`
27. `test_whole_project_expansion_union_and_exclusion_records`
28. `test_ignore_rules_changes_invalidate_even_when_selection_stays_allowed`
29. `test_mode_map_and_reparse_attribute`
30. `test_existing_snapshot_and_invalid_ids_do_not_overwrite`
31. `test_windows_short_root_names_are_canonicalized_after_link_checks`

預算測試用縮小的相同 policy 驗證等於／+1，另驗固定上限不可放大。真實 junction、hardlink 測外部 canary 不變；symlink 測試不以權限不足自動 skip。Linux mode 分支待 Linux 執行環境驗證。

## 驗證紀錄

- 本機沙盒外：`python -B -m unittest discover -s tests/v1 -q`：29 tests，OK。
- 本機沙盒外完整 V2：原目錄跑完 643 tests，47 failures／93 errors／1 skip。外層 make video 本身是 Git repo，干擾既有同層暫存 fixture；改用系統暫存區乾淨 clone 重跑，最終結果見交付回報。測試程序清除繼承的 `GIT_CONFIG_*`，避免 Windows 空值環境還原造成既有 fixture 假失敗。
- 本機真實 symlink：帳號沒有 SeCreateSymbolicLinkPrivilege，Developer Mode 未啟用，WinError 1314。保留失敗，不跳過；由 GitHub Windows runner 驗證真實 symlink 門檻。
- 初次 C1 CI `47045544966`：V1 通過、V2 的 24 個 C1 案例因 runner 8.3 短名與 Git 完整根路徑比較而誤拒；已修正並新增短名回歸測試。
- 最終完整 V2 與分支 CI 的 commit／run ID 由交付回報記錄，可依 `phase5b-c1` 分支核對。

## 與規格的差異及後續接點

- C1 不新增卡／Grant／invocation 欄位與清理 CLI 分流；依本輪範圍保留給 C5，收據已帶格式及 scope hashes。
- 額外提供兩個必填儲存根路徑與 `check_source`／`expand_read_scope`，讓無帳本的 C1 可獨立使用。
- index tree 使用不寫入來源 Git 的語意指紋，與 Git OID 分開命名。
- 核心程式約 504 行，超過 §9.4 的 350–450 行估計；保留完整路徑／index flags／ignore 指紋／清理檢查，未砍必要負例。
- 這份文件記錄本輪指派與限制；未變更動漫製作規範或私有 plans 內容。
