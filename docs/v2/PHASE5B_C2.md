# Phase 5b C2：可信收集與不可變封存

2026-12-03（台灣）。依 plans `3eaa276a13b77604e4c1e98603e415a54fd6483a` 的 `spec-5b-delivery-core.md`，§9 優先。程式基線為 C1 `563d9808c03d24eb15bbb48a3abeefd5b6f7b899`。

## 範圍與接點

- 只新增 `mah/delivery_artifact.py`、離線測試與本說明，並加入 .gitignore 白名單。
- `collect_candidate(run, snapshot, execution_evidence) -> SealedDelivery`；snapshot 是 C1 的 SnapshotBinding，回傳收據實際 bytes 的 SHA-256。
- `verify_delivery(sealed)` 重讀完整封存，驗外部保留的 receipt SHA、marker、每份檔案、manifest 投影、mode、D6 與執行證據雜湊鏈；不跑候選程式。
- C2 不接 Adapter、RunManager 或 CLI，不改帳本 schema。no_change／不完整／越界／超限以 LedgerError 拒絕；Run 狀態與 run_events 由 C4/C5 接線，不在此假寫事件。
- 不做 derive／child、全 repo guard、ADS 列舉或晚置換 handle 防護。選中來源與 HEAD/index 指紋沿用 C1 check_source。

## 可信執行證據契約（C5 的接點）

run 提供 run_id、task_sha256、card_sha256、grant_id、adapter、model_requested、permission_profile_sha256，以及可縮小的 delivery_limits。授權摘要同時綁定 snapshot receipt 與 D6。

ExecutionBinding 必須由可信控制端保留，含 invocation/capture/result/DONE/process receipt 的實際 bytes SHA-256，不能取 Worker 自報值。固定檔名位於 `runs_root/<run_id>/`：`invocation.json`、`capture.json`、`result.json`、`DONE`、`process.receipt.json`、`task.md`。

- invocation 綁 run/task、authorization_sha256、snapshot_receipt_sha256、directory-v1、Worker 路徑與 delegate-implement。
- capture 綁 invocation/result/task，exit_code 必為整數 0、termination=exited、capture_complete=true；timed_out/rate_limited/cancelled/partial/truncated/command_violation 必須明確為 false。
- result 必為 schema_version=2.0、同 run/template，status 為 completed、partial 或 blocked（後兩種只是提醒主控的標示，其餘檢查相同，failed 拒絕）；commands_run=[]。changed_files 去重後必須等於完整 inventory 算出的實際變更，patch／hash 自報不採信。
- DONE 綁 invocation/capture/result。process receipt 綁 invocation/capture/task，要求 owner_identity（PID 與建立 identity）、windows-job 或 linux-subreaper、tree_empty=true、capture_complete=true。
- 這是可信控制端的證據介面，不是同帳號防偽認證。C2 不啟動 Worker，也不把單一父 PID 消失當成程序樹證明；C5 必須提供真正受控 launcher 的觀測。測試使用實際先綁 Job 再放行的 toy Worker；Linux fixture 使用既有 subreaper launcher，沒有以孤立測試布林值冒充觀測。

## 收集、Git 與 D6

- 不用 Git ignore 列 Worker 檔案；C1 inventory 完整掃描 hidden／ignored／額外目錄，拒絕秘密、AI 設定、非 UTF-8、NUL、LFS、symlink/junction/reparse/hardlink。
- 比對全 base/candidate 聯集與 mode，逐一路徑核 create/modify/delete；唯讀檔不許變。Windows 保留原 mode，新檔 100644；不提供 chmod 授權介面。
- 先核路徑數與變更後 bytes，再將 base/candidate 複製入控制區，重掃 Worker 與來源，後續 Git 只讀封存副本。
- D6：20 個變更路徑、增刪合計 2000 行、patch 1 MiB、單一變更後檔案 1 MiB、變更後檔案合計 5 MiB。只能縮小。刪檔仍計路徑與刪行，after bytes=0；rename 為 delete+create，mode-only 一路徑、0 行。
- 私有 SHA-1 bare store 無 remote／歷史／alternates，空 config/template/hooks/attributes，清除繼承 GIT_*，禁止 filters/textconv/external diff、replace、lazy fetch、pager、fsmonitor。raw hash-object --no-filters --stdin 搭 NUL index-info；base/candidate 各用新 index，base commit 無 parent 且 identity/date/message 固定。
- 固定 diff 選項依 §3.2；numstat 共用相同語意選項，另以 --no-patch --numstat -z 選擇統計輸出。stdout 有界讀取，超限拒絕且不交付截斷 patch。
- 第二份獨立 store 從 raw base 重建，對同一 patch 執行 cached check/apply；比 tree、cat-file blob bytes、實體化 manifest 與 mode。過程不 checkout、不 git add、不在來源套 patch、不執行候選程式。

## 封存與重入

控制區 `.pending/delivery-<run_id>/` 固定 operation/time。各檔以 atomic_write flush/fsync 寫入，最後寫 canonical delivery.receipt.json 與 SEALED marker，逐檔重驗後同卷 rename 到 `delivery/<run_id>/`。

封存含 raw base/candidate、source/base/candidate manifest、snapshot receipt、執行證據、patch 與 mode maps。receipt 的 files 投影涵蓋除 receipt/marker 外全部檔案；外部 SealedDelivery.receipt_sha256 錨定 receipt，marker 不造成循環。沒有可變 gate/report 欄位；刪除的 source_guard 欄位明列 null，另記選中來源 before/after hash。

已封存重收只核檔與授權／執行綁定，回原收據，不重讀 Worker 或重新產生時間；完整 marker 的 pending 可完成 rename，未封存 pending 留診斷拒絕覆寫。外部可信狀態必須保留 receipt_sha256；C4/C5 以短交易登錄／復原，不由此模組替代資料庫 CAS。

## 測試與限制

所有測試前，必須在啟動測試的同一 PowerShell 移除全部 GIT_CONFIG*，並於沙盒外執行。完整 V2/V1 與 CI 證據保存在 .local 交接紀錄。

D6 各項等於／+1 以縮小的相同 policy 測試，另驗固定上限值與不可放大。mode-only 測試驗私有 Git primitive 跨平台保留 mode；Windows 收集不開 mode 編輯。Linux fixture 尚待 Linux 執行環境實跑，不宣稱已驗證。

本機沙盒外結果（各次啟動前均在同一 shell 清空 GIT_CONFIG*）：

- C2 專項：41 tests，284.107s，OK。
- 完整 V2：694 tests，864.115s；errors=1（僅 C1 symlink WinError 1314），skipped=1，無 failures。
- 完整 V1：29 tests，13.575s，OK。

測試方法如下（41 項；subTest 分支不另計 unittest 數量）：

1. `test_real_worker_create_modify_delete_unicode_bom_crlf_and_source_unchanged`
2. `test_changed_files_are_deduplicated_but_not_authoritative`
3. `test_wrong_changed_files_rejected`
4. `test_no_change_rejected`
5. `test_read_only_edit_rejected`
6. `test_wrong_scope_action_rejected`
7. `test_hidden_and_ignored_extra_file_is_not_skipped`
8. `test_extra_empty_directory_and_git_metadata_rejected`
9. `test_private_configuration_and_unsupported_content_rejected`
10. `test_hardlink_candidate_rejected_and_canary_unchanged`
11. `test_junction_or_symlink_candidate_rejected`
12. `test_selected_source_drift_rejected`
13. `test_index_tree_drift_rejected`
14. `test_unselected_source_bytes_are_not_a_full_repo_guard`
15. `test_base_tamper_rejected`
16. `test_worker_change_during_copy_retains_unsealed_diagnostics`
17. `test_execution_evidence_bytes_must_match_controller_hashes`
18. `test_execution_links_and_task_are_bound`
19. `test_partial_and_blocked_seal_but_failed_unknown_status_and_commands_are_rejected`
20. `test_nonzero_timeout_429_cancel_partial_truncation_and_violation_rejected`
21. `test_containment_observation_cannot_be_missing_or_best_effort`
22. `test_authorization_and_run_binding_rejected`
23. `test_d6_changed_paths_equal_and_one_over`
24. `test_d6_added_plus_deleted_lines_equal_and_one_over`
25. `test_d6_after_file_bytes_equal_and_one_over`
26. `test_d6_after_total_bytes_equal_and_one_over_excludes_read_only`
27. `test_d6_patch_bytes_equal_and_one_over_without_truncation`
28. `test_fixed_d6_ceilings_cannot_be_increased_or_boolean`
29. `test_rename_is_delete_plus_create`
30. `test_mode_only_private_git_roundtrip_counts_one_path_zero_lines`
31. `test_private_store_has_no_remote_history_or_alternates`
32. `test_raw_patch_and_base_commit_are_deterministic`
33. `test_hostile_attributes_config_hooks_and_git_environment_do_not_run`
34. `test_roundtrip_mismatch_never_publishes`
35. `test_every_archived_byte_marker_and_receipt_are_bound`
36. `test_extra_archive_file_or_directory_is_rejected`
37. `test_recollection_reuses_immutable_bytes_without_worker`
38. `test_sealed_pending_publication_resumes_without_new_receipt`
39. `test_unsealed_pending_is_retained_and_not_overwritten`
40. `test_all_deleted_candidate_and_empty_create_only_base`
41. `test_duplicate_nonfinite_and_noncanonical_json_rejected`
