# 共同開發

主控與一位 Worker 從同一個基準各改自己負責的檔案。mah 把雙方成果整合，過安全閘門，再依核准時凍結的測試做獨立驗收，最後出一份報告。使用者看過報告，明確說「採納並套用」後，才寫回專案。

目前的限制：

- Worker 只有離線替身。`dispatch` 需要用 `--edits-file` 提供 Worker 的修改內容。真實模型尚未接上。
- 只支援修改既有的 UTF-8 文字檔，不支援新增或刪除檔案。

## 規則

- 主控只在 `controller_workspace` 修改自己負責的檔案，不直接改使用者的專案。
- 共同開發卡要讓使用者看完整的 `card_text`，並取得這張卡的同意後才核准。不得代替使用者核准。
- 整合卡由 mah 自動建立，只允許本機確定性整合，不送任何模型。它沿用共同開發卡的同一次核准。如果共同開發卡是用終端手動核准的，整合卡也要使用者用同樣方式核准。
- 報告的 `text` 要完整交給使用者。只有使用者對這份報告明確說「採納並套用」，才能執行 `apply`；說不要就執行 `reject`。沉默、先前的同意或核准共同開發卡，都不算採納。
- 驗收失敗、閘門阻擋或來源已變動時不寫回。要照實告訴使用者，由主控繼續處理。

## 步驟

1. 寫任務檔，以及整合後要跑的獨立驗收計畫 JSON：

   ```json
   [{"test_id": "unit", "argv": ["python", "-m", "pytest", "-q"], "cwd_relative": "."}]
   ```

2. 準備（不核准、不派工）：

   ```text
   python -B -m mah joint prepare --repo <repo> --task-id <任務識別碼> --task-file <任務檔> --controller-file <主控檔案> --worker-file <Worker 檔案> --shared-file <共用唯讀檔> --plan-file <驗收計畫.json>
   ```

   檔案參數都可以重複。把輸出的 `card_text` 給使用者看，然後停下來等回覆。

3. 使用者同意後：

   ```text
   python -B -m mah grant approve <card_id> --sha <card_sha256> --via codex_prompt
   python -B -m mah joint dispatch --task-id <任務識別碼> --task-file <任務檔> --edits-file <Worker 修改.json>
   ```

4. 主控在 `controller_workspace` 完成自己的修改，然後依序執行：

   ```text
   python -B -m mah joint accept-worker --task-id <任務識別碼>
   python -B -m mah joint integrate --task-id <任務識別碼>
   python -B -m mah joint accept --task-id <任務識別碼>
   python -B -m mah joint report --task-id <任務識別碼>
   ```

   `report` 可以加 `--summary-file`，提供雙方目標、修改、開發自測、風險、異議與未知事項。

5. 依使用者對報告的決定，二選一：

   ```text
   python -B -m mah joint apply --task-id <任務識別碼> --decision-ref final:<識別碼> --reason <理由>
   python -B -m mah joint reject --task-id <任務識別碼> --decision-ref final:<識別碼> --reason <理由>
   ```

任何時候都可以用 `python -B -m mah joint status --task-id <任務識別碼>` 查看 `next`：

| `next` | 意思 |
| --- | --- |
| `await_user_approval` | 等使用者同意共同開發卡 |
| `dispatch_worker` | 已核准，派 Worker |
| `controller_edit_then_accept_worker_and_integrate` | 主控完成修改後，驗收 Worker 的部分並整合 |
| `accept` | 執行獨立驗收 |
| `acceptance_failed` | 驗收沒過，不會寫回，告訴使用者並由主控處理 |
| `inspect_integration_gate` | 閘門阻擋，看整合結果的原因 |
| `report` | 產生報告 |
| `await_user_decision` | 報告已交給使用者，等「採納並套用」或拒絕 |
| `recover_apply` | 已採納但寫回沒完成，執行 `python -B -m mah joint recover --task-id <任務識別碼>` |
| `done`／`rejected` | 已寫回／已拒絕 |
