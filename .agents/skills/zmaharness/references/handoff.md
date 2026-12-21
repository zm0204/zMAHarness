# 共同開發的主控交接（開發中）

只接手同一台電腦、同一份 mah 本機帳本中已派出 Worker 的[共同開發](joint.md)。沿用原設定檔。不要匯入外部對話、重新出卡或派工。交接不需要作者再次核准。

## 找出任務和交接

1. 執行 `python -B -m mah joint list`，核對 `task_id`、Worker 狀態、現任主控和世代。還沒有 Worker Run 的任務繼續走原流程。
2. 選兩個不同的公開代稱。首次交接時，原主控執行下列指令。如果舊對話已無法繼續，由作者指定的接手對話在本機完成首次登記。代稱和操作識別碼不得含對話內容、私人路徑或金鑰。

   ```text
   python -B -m mah joint handoff --task-id <任務> --controller alpha --to bravo --operation-id move-1
   ```

   成功就換手，原主控立即停止編輯和推進。若回覆遺失，只能原樣重試最後一次交接。再次換手時，用現任主控的代稱、當前租約和新的操作識別碼。

   ```text
   python -B -m mah joint handoff --task-id <任務> --controller bravo --lease <當前租約> --to charlie --operation-id move-2
   ```

3. 新主控執行下列指令，從本機核對歷次交接、卡片、Grant、Run 和交付證據。取得的 `lease` 只適用於當前任務和世代。租約用來擋住過期操作，同一帳號下的主控仍需遵守作者指定的分工。

   ```text
   python -B -m mah joint takeover --task-id <任務> --controller bravo
   python -B -m mah joint status --task-id <任務> --controller bravo --lease <當前租約>
   ```

   `packet` 是換手時的摘要，`events`、`worker`、`grant` 和 `integration` 供查核現況。用時、用量、費用的 `null` 一律回報「未知」。工作目錄只在本機 `status` 查閱。不要把路徑、原始紀錄或完整對話放進交接摘要。

## 依最新的 `next` 操作

以下每個步驟都沿用 `--task-id <任務> --controller bravo --lease <當前租約>`。每步後再查 `takeover`。若代稱、租約、證據或雜湊不符，停止並檢查，不要改帳本或重試派工。

| `next` | 主控操作 |
| --- | --- |
| `observe` | Worker 還在執行，只查狀態。 |
| `accept_worker` | 用 `joint accept-worker` 收集既有結果並驗收 Worker。 |
| `controller_edit` | 在 `status` 的 `controller_workspace` 只完成卡上主控負責的部分。 |
| `integrate` | 用 `joint integrate` 在本機整合並過閘門。 |
| `accept` | 用 `joint accept` 執行已凍結的獨立驗收。若 `integration.acceptance_expired` 為真，同一指令會在同一封存候選的新副本重驗。不得重派、重新整合或沿用舊報告。 |
| `report` | 用 `joint report` 產生最新報告。重驗已入帳但程序中斷時，也從這一步繼續。 |
| `await_user_decision` | 用 `joint report` 讀回同一份報告，完整呈現 `text` 並保存該次的 `report_sha256`。不可替換摘要。只在作者明確決定後執行下方的套用或拒絕指令。 |
| `acceptance_failed`、`inspect_integration_gate`、`stop_and_inspect`、`reconcile` | 停止並檢查失敗、來源或證據，不能寫回。 |
| `recover_apply` | 只用 `joint recover` 復原中斷的寫回。不得再次套用。 |
| `done`、`rejected` | 已結束。 |
| 其他狀態 | 停止推進，核對 `reasons`、閘門、驗收與寫回紀錄。`SUBMISSION_UNKNOWN` 不得當成未派工。 |

驗收自通過起有效 30 分鐘，期限見 `integration.acceptance_expires_at`。換手與讀回報告都不延長效期。過期後依序重驗、出新報告，再請作者決定。每次套用都要帶作者看過的那一份報告的完整雜湊。若設定為 `manual_cli`，由作者在互動終端核對並親自輸入確認碼。

```text
python -B -m mah joint apply --task-id <任務> --controller bravo --lease <當前租約> --report-sha256 <作者看過的報告雜湊> --decision-ref final:<識別碼> --reason <理由>
python -B -m mah joint reject --task-id <任務> --controller bravo --lease <當前租約> --decision-ref final:<識別碼> --reason <理由>
```

Worker Grant 過期時，尚未整合或從未通過驗收的任務必須停止。已整合、封存且曾通過獨立驗收的候選，只要租約有效、來源、候選雜湊與凍結計畫都沒變，仍可依 `next` 本機重驗、出報告並等作者做最終決定。重驗不呼叫模型、不新增 Run、不消耗 Grant。舊報告一律不能寫回。

範圍不符或 `requires_user_approval` 為真時，停止並告知作者。重派、換模型、增加費用或擴權一律需要另外同意。可用 `takeover --intent retry` 查核限制，這不會執行重試或取得授權。
