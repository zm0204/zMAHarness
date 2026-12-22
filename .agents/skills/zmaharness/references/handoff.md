# 共同開發的主控交接（開發中）

只接手同一台電腦、同一份 mah 本機帳本中已派出 Worker 的[共同開發](joint.md)。沿用原設定檔。不要匯入外部對話、重新出卡或派工。交接不需要作者再次核准。

## 找出任務和交接

1. 執行 `python -B -m mah joint list`，核對 `task_id`、Worker 狀態、現任主控和世代。Windows 也要沿用帳本的大小寫。還沒有 Worker Run 的任務繼續走原流程。某列顯示 `reconcile` 和 `invalid_handoff_history` 時，停止該任務並查核完整帳本，其他任務可分別接手。不要把空白的主控或世代解讀成從未交接。
2. 選兩個不同的公開代稱。首次交接時，原主控執行下列指令。如果舊對話已無法繼續，由作者指定的接手對話在本機完成首次登記。代稱和操作識別碼不得含對話內容、私人路徑或金鑰。

   ```text
   python -B -m mah joint handoff --task-id <任務> --controller alpha --to bravo --operation-id move-1
   ```

   換手前先存檔、停用延後寫入。成功後原主控立即停止編輯和推進。若回覆遺失，只能原樣重試最後一次交接。再次換手時，用現任主控的代稱、當前租約和新的操作識別碼。

   `RESERVED`、`PREPARED`、`LAUNCHING` 表示尚未確認啟動，交接會暫緩。等原派工確認啟動再重查狀態、重試交接。任務鎖忙碌時等待既有操作完成，再查 `status` 或 `takeover`。都不得重送派工。若交接包、錨點或頭部不一致，保留現場，從同一份完整備份核對與復原，不能手改世代或刪掉部分紀錄。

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
| `observe` | Worker 執行中、有人正在收集（`collection_pending`），或閘門檢查中（`gate_pending`）。只觀察，稍後持原租約再查 `takeover`。同一 Run、交付與檢查通過後，可在同一代繼續。 |
| `accept_worker` | 用 `joint accept-worker` 收集既有結果並驗收 Worker。若收到收集忙碌，停止收集，稍後再查 `takeover`。不得重派或自行清理暫存區。 |
| `controller_edit` | 在 `status` 的 `controller_workspace` 只完成卡上主控負責的部分。 |
| `review_controller_changes` | 交接時已完成的檔案有變動。先依下方步驟核對差異，再由現任主控確認整合。 |
| `integrate` | 用 `joint integrate` 在本機整合並過閘門。 |
| `accept` | 用 `joint accept` 執行已凍結的獨立驗收。若 `integration.acceptance_expired` 為真，同一指令會在同一封存候選的新副本重驗。不得重派、重新整合或沿用舊報告。 |
| `report` | 用 `joint report` 產生最新報告。重驗已入帳但程序中斷時，也從這一步繼續。 |
| `await_user_decision` | 用 `joint report` 讀回同一份報告，完整呈現 `text` 並保存該次的 `report_sha256`。不可替換摘要。只在作者明確決定後執行下方的套用或拒絕指令。 |
| `inspect`、`acceptance_failed`、`inspect_integration_gate`、`stop_and_inspect` | 檢查失敗或閘門阻擋，停止推進並查閱失敗原因，不能寫回。 |
| `reconcile` 或證據驗證錯誤 | 停止推進。檢查來源、授權、收據、檢查識別碼及交接記錄。缺件、損壞或識別碼不符時不得靠再交接、覆寫紀錄或重派解除。 |
| `recover_apply` | 用 `joint recover`，不得重送決定。尚未開始寫入且驗收仍有效時，會核對原決定、最新報告雜湊、封存候選和來源後開始寫回。尚未開始寫入就過期時，記為未寫回並結束任務。寫入開始後才中斷時，只撤回中斷的寫入。即使 Worker 收據或報告遺失，仍能憑有效租約、任務與整合 Run 綁定、寫回日誌、備份和目標撤回。資料不符或鎖忙碌就停止檢查。 |
| `expired_unapplied` | 首次寫入前驗收已過期。未寫回，任務已結束。不得重驗或重送決定。作者要繼續時須重新出卡。 |
| `writeback_stopped` | 寫回已中止或已完整撤回。先查原因，不得重送決定。若舊決定缺少確認紀錄，須重新出卡。 |
| `done`、`rejected` | 已結束。 |
| 其他狀態 | 停止推進，核對 `reasons`、閘門、驗收與寫回紀錄。`SUBMISSION_UNKNOWN` 不得當成未派工。 |

收集忙碌（結束碼 30）時只觀察，稍後再查。若 `COLLECTING` 持續不變，先查原收集程序與現有交付，無法確認就停下。檢查失敗與檢查中要分開處理。不得直接執行一般交付命令繞過租約。

交接前後，Worker 和整合 Run 都只能循 `mah joint` 操作。不可使用一般的 `verify`、`accept`、`reject`、`reject-result`。先查 `joint status`，已交接則依 `joint takeover` 的 `next` 接續。

## 中斷後接續

- `pending_integration` 代表帳本已有唯一且核對相符的整合提案。查詢只預覽，用 `joint integrate` 在鎖內重驗並接回同一張卡。出現 `invalid_integration_proposal`、多張提案或整合紀錄對不上就停止待查，不要再提案。
- 交接後重驗的報告已釘選、快取尚未寫入時，先查 `takeover`。現任主控明確帶上 `--controller` 和 `--lease` 執行 `joint takeover` 或 `joint report`，核對最新報告、收據、候選和計畫後才會補回快取。已存在但與最新釘選不符的快取不得覆寫，缺少報告檔或證據不符也要停止待查。

## 確認主控接續編輯

第 2 版交接包的 `controller_changes` 只記錄主控已修改檔案的相對名稱與 SHA-256。先前未修改的分工檔案仍可接續編輯。第 1 版或無法確認舊摘要時，必須檢閱全部現有主控修改，舊摘要顯示為 `null`。

1. 讀取最新 `takeover` 的 `controller_diff`，逐檔比對 `path`、`before_sha256` 和 `after_sha256`，在本機工作副本查看實際內容與來源差異。遇到舊編輯器延後存檔，先還原不該有的修改，再查一次。
2. 確認保留這一版時，現任主控才可使用同次回覆的 `controller_review_sha256` 執行下列指令。此確認不需要作者額外核准。若先要再次換手，檢閱後在 `joint handoff` 加上同一參數。不要自動複製雜湊跳過檢閱。

   ```text
   python -B -m mah joint integrate --task-id <任務> --controller bravo --lease <當前租約> --confirm-controller-sha256 <已檢閱的完整雜湊>
   ```

3. 檔案或租約再變動就重新查閱。確認不會授權改分工或重派。已經有整合 Run 時，只接續該 Run。

若已經封存整合卡、尚未建立整合 Run，`sealed_controller_changed` 表示工作副本與該卡內容不同。`controller_diff` 的舊摘要此時來自封存版本。先保留接續修改，核對並還原到已封存的版本，再查 `takeover`。不可用確認參數替換已封存的內容。

## 驗收與作者決定

驗收自通過起有效 30 分鐘，期限見 `integration.acceptance_expires_at`。換手與讀回報告都不延長效期。過期後依序重驗、出新報告，再請作者決定。每次套用都要帶作者看過的那一份報告的完整雜湊。若設定為 `manual_cli`，由作者在互動終端核對並親自輸入確認碼。

```text
python -B -m mah joint apply --task-id <任務> --controller bravo --lease <當前租約> --report-sha256 <作者看過的報告雜湊> --decision-ref final:<識別碼> --reason <理由>
python -B -m mah joint reject --task-id <任務> --controller bravo --lease <當前租約> --decision-ref final:<識別碼> --reason <理由>
```

Worker Grant 過期時，尚未整合或從未通過驗收的任務必須停止。已整合、封存且曾通過獨立驗收的候選，只要租約有效、來源、候選雜湊與凍結計畫都沒變，仍可依 `next` 本機重驗、出報告並等作者做最終決定。重驗不呼叫模型、不新增 Run、不消耗 Grant。舊報告一律不能寫回。

範圍不符或 `requires_user_approval` 為真時，停止並告知作者。重派、換模型、增加費用或擴權一律需要另外同意。可用 `takeover --intent retry` 查核限制，這不會執行重試或取得授權。

## 團隊任務的主控交接

`mah joint list` 中標為 `kind=team` 的任務使用 `mah team`。請在同一台電腦沿用同一份設定和本機帳本。任務代號沿用原大小寫，主控用公開代稱。交接不需另行核准，原卡的分工、輪次、期限和決定權不變。

1. 原主控存檔、停用延後寫入，先用 `status` 核對進度。已核准的團隊卡可在第一輪之前或輪次之間換手。

   ```text
   python -B -m mah team status --task-id sample --controller-id alpha
   python -B -m mah team handoff --task-id sample --controller-id alpha --to bravo --operation-id move-1
   ```

2. 成功後原主控停止操作。若回覆遺失，只能原樣重試最後一次交接，包含相同的代稱、租約、操作識別碼和差異確認。接手者查詢當前租約及下一步。

   ```text
   python -B -m mah team takeover --task-id sample --controller-id bravo
   python -B -m mah team status --task-id sample --controller-id bravo --lease <租約>
   ```

3. 租約格式為 `世代.交接包的完整 SHA-256`，只適用於這個任務的現任主控。第一次交接後，所有推進指令都要帶 `--controller-id` 和當前 `--lease`。再次換手也一樣，即使沿用舊代稱也要換新租約。

   ```text
   python -B -m mah team handoff --task-id sample --controller-id bravo --lease <租約> --to charlie --operation-id move-2
   ```

### 從接手資訊繼續

`packet` 保留交接當時的紀錄。依即時的 `workers`、`runs`、`discussion`、`integration` 和 `next_step` 操作，每步後重新查 `takeover`。任務標題或異議摘要無法安全顯示時，請在本機用 `status` 查看原卡、留言和工作副本。不要把私人路徑、原始對話或憑證放進摘要。

| 情況 | 接手方式 |
| --- | --- |
| 任務忙碌、已出輪次卡但未保留、`RESERVED`、`PREPARED`、`LAUNCHING` | 暫緩交接，等原派工確認啟動。若程序中斷，先核對同一張卡與同一個 Run，不能另派一輪。 |
| `observe` | 只能觀察。等現有 Worker 結束，依 `accept_worker` 指示用 `team accept-worker --run-id <原 Run>` 收集和驗收。 |
| `discussion.unprocessed` 或 `needs_review` | 前者以原 Run 驗收並處理留言。後者先檢查，再於同一指令加 `--close-reason <理由>`。重試沿用原處理結果。 |
| `discussion.open_disputes` | 用 `ref` 查明上下文。技術異議由主控用 `team post` 裁決。需求歧義須作者決定，才可用 `team decide` 記錄。 |
| `dispatch` | 依 `used`、`remaining`、`latest`、`latest_run` 和 `stale` 核對可用輪次與過時成果，按 `next_step` 接續原卡。不可重設輪數。 |
| `review_controller_changes` | 依下方步驟確認主控檔案。 |
| `integrate` | 討論已處理且成果有效後，在本機執行 `team integrate`。已啟動的整合只能接續原 Run。 |
| `accept`、`report` | 依序驗收同一份整合候選、產生報告。驗收過期時須重驗，交接不會延長期限。 |
| `await_user_decision` 且有 `integration.report_sha256` | 請作者看雜湊相符的同一份完整報告。不可替換報告、重送決定或代為核准。 |
| `recover_apply` | 已採納，只能復原既有寫回。不能再次套用、拒絕或派工。 |
| 狀態不明、證據不符、交接紀錄損壞或缺漏 | 停止並檢查完整帳本與封存。不得重派、改世代、重建卡片或以再次交接解除。已完成、已拒絕或已關閉的任務不再交接。 |

交接時會記下主控分工內各檔案的 SHA-256。檔案變動後，逐一核對 `controller_diff` 的路徑和前後雜湊，在本機查看實際差異。確認要保留的版本後，才可帶這次 `takeover` 的 `controller_review_sha256` 整合。若要先轉交下一位主控，在 `team handoff` 加同一參數。檔案或租約再變動就重新檢閱，勿自動帶入確認值。

```text
python -B -m mah team integrate --task-id sample --controller-id charlie --lease <租約> --confirm-controller-sha256 <已檢閱的完整雜湊>
```
