# 已派出 Worker 的任務換主控（開發中）

**作者說「接手」時先看[接力](relay.md)。** 只有 `mah joint list` 或 `mah team list` 列出的任務才用這份說明。一個 AI 自己做的工作沒有 Worker，不在這兩份清單裡。

只接手同一台電腦、同一份 mah 本機帳本中的任務，沿用原設定檔。不要匯入外部對話、重新出卡或派工。交接不需要作者再次核准。單一 Worker 的[共同開發](joint.md)看下面幾節，兩位 Worker 的看[團隊任務的主控交接](#團隊任務的主控交接)。

## 找出任務和交接

1. 執行 `python -B -m mah joint list`，核對 `task_id`、Worker 狀態、現任主控和世代。Windows 也要沿用帳本的大小寫。還沒有 Worker Run 的任務繼續走原流程。某列顯示 `reconcile` 和 `invalid_handoff_history` 時，停止該任務並查核完整帳本，其他任務可分別接手。不要把空白的主控或世代解讀成從未交接。
2. 選兩個不同的公開代稱。首次交接時，原主控執行下列指令。如果舊對話已無法繼續，由作者指定的接手對話在本機完成首次登記。代稱和操作識別碼不得含對話內容、私人路徑或金鑰。

   ```text
   python -B -m mah joint handoff --task-id <任務> --controller alpha --to bravo --operation-id move-1
   ```

   換手前先存檔、停用延後寫入。成功後把 `next_step` 整行交給下一位主控照貼，原主控立即停止。若回覆遺失，只能原樣重試最後一次交接。再次換手時，用現任主控的代稱、當前租約和新的操作識別碼。

   `RESERVED`、`PREPARED`、`LAUNCHING` 表示尚未確認啟動，交接會暫緩。等原派工確認啟動再重查狀態、重試交接。任務鎖忙碌時等待既有操作完成，再查 `status` 或 `takeover`。都不得重送派工。若交接包、錨點或頭部不一致，保留現場，從同一份完整備份核對與復原，不能手改世代或刪掉部分紀錄。

   ```text
   python -B -m mah joint handoff --task-id <任務> --controller bravo --lease <當前租約> --to charlie --operation-id move-2
   ```

3. 新主控執行下列指令，從本機核對歷次交接、卡片、Grant、Run 和交付證據。取得的 `lease` 只適用於當前任務和世代。租約用來擋住過期操作，同一帳號下的主控仍需遵守作者指定的分工。

   ```text
   python -B -m mah joint takeover --task-id <任務> --controller bravo
   python -B -m mah joint status --task-id <任務> --controller bravo --lease <當前租約>
   ```

   `packet` 是換手時的摘要，其他欄位供查核現況。用時、用量、費用的 `null` 一律回報「未知」。不要把路徑、原始紀錄或完整對話放進交接摘要。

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
| `recover_apply` | 用 `joint recover`，不得重送決定。尚未開始寫入且驗收仍有效時，會核對原決定、最新報告雜湊、封存候選和來源後開始寫回。尚未開始寫入就過期時，記為未寫回並結束任務。寫入開始後才中斷時，只撤回中斷的寫入。即使 Worker 收據或報告遺失，仍能憑有效租約、任務與整合 Run 綁定、寫回日誌、備份和目標撤回。資料不符或鎖忙碌就停止檢查。寫入後又被改過的檔案不會動，回覆會附上 `unfinished_writeback`，處理方式見[復原後還有檔案無法處理](relay.md#復原後還有檔案無法處理)，指令是 `joint settle`。結束後這個任務停止，要繼續須重新出卡。 |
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

驗收自通過起有效 30 分鐘，期限見 `integration.acceptance_expires_at`。換手與讀回報告都不延長效期。過期後若要採納，依序重驗、出新報告，再請作者決定。每次套用都要帶作者看過的那一份報告的完整雜湊。若設定為 `manual_cli`，由作者在互動終端核對並親自輸入確認碼。

```text
python -B -m mah joint apply --task-id <任務> --controller bravo --lease <當前租約> --report-sha256 <作者看過的報告雜湊> --decision-ref final:<識別碼> --reason <理由>
python -B -m mah joint reject --task-id <任務> --controller bravo --lease <當前租約> --report-sha256 <最新報告完整雜湊> --decision-ref final:<識別碼> --reason <理由>
```

整合過閘門後，作者可隨時拒絕。若目前驗收已有報告，須帶最新完整雜湊，驗收過期也一樣。首次驗收前、尚未出報告或重驗後還沒出新報告時，省略 `--report-sha256` 和其值。專案有新編輯仍可拒絕或取回原報告。驗收失敗時不需再拒絕。每次新決定都要使用同一本帳內從未用過的代號，交接後須帶現任主控與租約。

Worker Grant 過期時，尚未整合或從未通過驗收的任務必須停止推進，整合已過閘門仍可拒絕。已整合、封存且曾通過獨立驗收的候選，只要租約有效、來源、候選雜湊與凍結計畫都沒變，仍可依 `next` 本機重驗、出報告並等作者做最終決定。重驗不呼叫模型、不新增 Run、不消耗 Grant。舊報告一律不能寫回。

範圍不符或 `requires_user_approval` 為真時，停止並告知作者。重派、換模型、增加費用或擴權一律需要另外同意。可用 `takeover --intent retry` 查核限制，這不會執行重試或取得授權。

## 團隊任務的主控交接

`kind=team` 的任務使用 `mah team`。在同一台電腦沿用原設定與帳本。團隊卡核准後即可換手，不需重新核准，分工、輪次、期限和作者決定權都不變。

### 登記與接手

以下接續[團隊開發](team.md)的離線範例第 2 節。先備妥第 3 節的 JSON 檔。原主控 `lead` 收完第一輪後存檔、停用延後寫入，核對進度再交給 `bravo`。代稱和操作代號須能公開。任務代號須保留原大小寫。

```text
python -B -m mah team status --task-id sample --controller-id lead
python -B -m mah team handoff --task-id sample --controller-id lead --to bravo --operation-id move-1
```

交接成功時，`next_step` 是下一位主控可以照貼的一整行指令，含設定檔的完整路徑、任務代號、主控代號和租約。把這一行和 `message` 註明的執行位置原樣交給對方。

只知道專案、不知道任務代號時，先查唯讀清單。設定檔不在預設位置時，在 `mah` 後加 `--config <設定檔>`。每列有任務代號、專案、目前主控、階段和期限，核對後執行該列的 `next_step`。某列顯示 `reconcile` 時停止那個任務，先查帳本。

```text
python -B -m mah team list
```

交接成功後原主控停止編輯與操作。之後的指令都會擋下，並說明現在由誰負責。原主控不要執行 `takeover`，照樣交給現任主控接續。若回覆遺失，只能原樣重試最後一次交接。新主控用 `takeover` 取得 `lease`。每次換手後都要更新租約，即使再次使用舊代稱也一樣。忘記租約時，用現任代稱、不帶租約重查 `takeover`。

```text
python -B -m mah team takeover --task-id sample --controller-id bravo
python -B -m mah team status --task-id sample --controller-id bravo --lease <租約>
```

Worker 執行中也能交接。原主控還在等的派工指令會在 Worker 結束後說明已交接給誰、Worker 有沒有做完，附 `run_id` 和用量，結束碼為 31。這不是派工失敗，也沒有收件。現任主控查 `status` 後對同一個 Run 執行 `accept-worker`，不可重派。

`packet` 是交接當時的摘要。以目前的 `status` 或 `takeover` 回傳的 `next_step` 為準，保留任務代號、現任主控和完整租約，將尖括號連同內容換成實際參數。只在本機用 `status` 查看原卡、留言與工作副本，勿把私人路徑、原始對話或憑證寫入摘要。

| 階段或線索 | 接手後的下一步 |
| --- | --- |
| 輪次卡尚未啟動、`RESERVED`、`PREPARED`、`LAUNCHING` | 暫緩交接。等原派工確認啟動，若中斷先核對原卡和 Run。 |
| Worker 執行中或任務鎖忙碌 | 團隊指令會自動等最多 30 秒。等不到就查進度，再重送同一個指令。若結束時鎖被占用，依指示對原 Run 執行 `accept-worker`，不可重派。 |
| Worker 的 `reason` 為 `awaiting_collection` | 顯示「Worker 已結束，等待收件」。依 `next_step` 對原 Run 收件，不用再等。`busy` 才是還在執行。 |
| `unprocessed`、`needs_review`、`open_disputes` | 收件並處理留言。須檢查時加 `--close-reason`。技術異議由主控裁決，需求歧義先問作者。 |
| 開發中 | 依 `workers`、`stale` 和剩餘輪數派工、收件。可以整合時若 `message` 列出還有輪次沒用，先核對卡上有沒有分段工作要做。沒有就照常整合。完成主控分工並解決異議後才整合。已啟動的整合只接續原 Run。 |
| `review_controller_changes` | 先核對主控檔案差異，再確認整合或再次交接。 |
| `controller_edit` | 先在主控副本完成 `unchanged_controller_files` 列出的分工，再查進度。 |
| `clock_error` | 校正系統時間後再查進度。 |
| `pending_acceptance`、`pending_report` | 前者用 `accept` 在新副本獨立驗收，後者用 `report` 出報告。 |
| `awaiting_decision` | 用 `report` 讀回原報告。等作者決定後才選 `decision_steps` 中的採納或拒絕指令。 |
| `acceptance_expired` | 交接不延長 30 分鐘驗收期限。若要採納，先對同一候選重跑 `accept`、`report`，請作者重新決定。 |
| 團隊授權過期、整合已過閘門但從未通過驗收 | 作者仍可拒絕。若要繼續開發，換新任務代號重新提案。 |
| `write_pending` | 只用 `recover` 接續或撤回原寫回，不再送決定。撤回後仍有檔案無法處理時，由作者決定是否執行 `decision_steps` 的 `settle`。 |
| 已完成、拒絕、撤回、寫入前過期或關閉 | 核對結果後停止，不再交接。 |
| 閘門阻擋、驗收失敗、證據不符或狀態不明 | 停止並檢查帳本和封存，勿改世代、重派或再交接。 |

### 接續開發、整合與驗收

本例由 `bravo` 裁決換行格式。**先等作者回答索引順序**，確認答覆與 `answer.json` 一致才執行 `decide`。依序派工，每次用剛取得的 `run_id` 收件。

```text
python -B -m mah team post --task-id sample --controller-id bravo --lease <租約> --request-id newline --body-file ruling.json
python -B -m mah team decide --task-id sample --controller-id bravo --lease <租約> --decision-ref answer-1 --body-file answer.json
python -B -m mah team dispatch --task-id sample --controller-id bravo --lease <租約> --worker worker-1 --round 2 --instructions 核對大小寫 --edits-file one.json
python -B -m mah team accept-worker --task-id sample --controller-id bravo --lease <租約> --run-id <run_id>
python -B -m mah team dispatch --task-id sample --controller-id bravo --lease <租約> --worker worker-2 --round 1 --edits-file two.json
python -B -m mah team accept-worker --task-id sample --controller-id bravo --lease <租約> --run-id <run_id>
```

依第 3 節在 `controller_workspace` 完成 `main.txt`，再查差異。

```text
python -B -m mah team takeover --task-id sample --controller-id bravo --lease <租約>
```

逐一比對 `controller_diff` 的路徑、前後雜湊和實際內容。確認保留後才可用這次的 `controller_review_sha256`。若先交接，將同一確認參數加在 `handoff`。檔案或租約改變須重新檢閱。沒有差異則省略確認參數。閘門通過才驗收，驗收通過才出報告。

```text
python -B -m mah team integrate --task-id sample --controller-id bravo --lease <租約> --confirm-controller-sha256 <已檢閱的完整雜湊>
python -B -m mah team accept --task-id sample --controller-id bravo --lease <租約>
python -B -m mah team report --task-id sample --controller-id bravo --lease <租約>
```

### 等作者決定時再次交接

`bravo` 用目前租約和新的操作代號交接。`charlie` 用新租約讀回同一份報告。核對 `report_sha256`，把完整 `text` 和 `patch_path` 交給作者。不得用不同的自測內容替換原報告。

```text
python -B -m mah team handoff --task-id sample --controller-id bravo --lease <租約> --to charlie --operation-id move-2
python -B -m mah team takeover --task-id sample --controller-id charlie
python -B -m mah team report --task-id sample --controller-id charlie --lease <新租約>
```

**依作者決定二選一**，使用新的決定代號與作者的理由。原卡或目前設定為 `manual_cli` 時，兩種決定都須作者在互動終端親自確認。只有沒有阻擋項目且作者明確說「採納並套用」才執行以下指令。

```text
python -B -m mah team apply --task-id sample --controller-id charlie --lease <新租約> --report-sha256 <report_sha256> --decision-ref final:yes-1 --reason 作者確認索引順序並採納
```

若作者拒絕，改用下列指令，專案維持原樣。整合過閘門後即使未驗收或驗收已過期也能拒絕。目前驗收已有報告時須附該份報告的最新完整雜湊。尚未出報告或重驗後還沒出新報告時，省略 `--report-sha256` 和其值，直接拒絕即可。請保留現任主控和租約，使用同一本帳內全新的決定代號。專案檔案、index 或 HEAD 有變更時仍可取回原報告和拒絕。驗收失敗、團隊關閉或被取代時，任務已結束，不須再拒絕。

```text
python -B -m mah team reject --task-id sample --controller-id charlie --lease <新租約> --report-sha256 <report_sha256> --decision-ref final:no-1 --reason 作者拒絕此版
```

回覆遺失先查狀態。

```text
python -B -m mah team status --task-id sample --controller-id charlie --lease <新租約>
```

只在 `write_pending` 時復原。首次寫入前且驗收仍有效會接續寫回，已過期則結束。部分寫入會撤回。若有衝突，先保留備份並請作者核對。

```text
python -B -m mah team recover --task-id sample --controller-id charlie --lease <新租約>
```
