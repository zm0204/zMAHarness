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
| `accept` | 用 `joint accept` 執行已凍結的獨立驗收。 |
| `report` | 用 `joint report` 產生一份報告。 |
| `await_user_decision` | 用 `joint report` 讀回同一份報告，完整呈現 `text`。等作者明確決定後，依原流程執行 `joint apply` 或 `joint reject`，附上 `--decision-ref` 和 `--reason`。 |
| `recover_apply` | 只用 `joint recover` 復原中斷的寫回。不得再次套用。 |
| `done`、`rejected` | 已結束。 |
| 其他狀態 | 停止推進，核對 `reasons`、閘門、驗收與寫回紀錄。`SUBMISSION_UNKNOWN` 不得當成未派工。 |

一次派工已用盡的 Grant 只能核對既有工作。不得用它再派 Worker。若過期、範圍不符或 `requires_user_approval` 為真，停止並告知作者。重派、換模型、增加費用或擴權一律需要另外同意。可用 `takeover --intent retry` 查核限制，這不會執行重試或取得授權。
