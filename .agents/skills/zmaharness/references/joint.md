# 共同開發（開發中）

主控與一位 Worker 從同一個基準各改自己負責的檔案。mah 把雙方成果整合，過安全閘門，再依核准時凍結的測試做獨立驗收，最後出一份報告。使用者看過報告，明確說「採納並套用」後，才寫回專案。

目前的限制：

- 預設 Worker 是離線替身 `fake`。只有在使用者明確要求真實 Worker、看過完整卡片並核准這次派工後，才可派 `claude-print` 或 `codex-exec`。前一次同意不適用於新的派工。
- 只支援修改既有的 UTF-8 文字檔，不支援新增或刪除檔案。

## 選哪一位真實 Worker

| | `claude-print` | `codex-exec` |
| --- | --- | --- |
| 做法 | 自己在工作副本讀寫檔案 | 提案式。只收到卡上列出的檔案內容，回傳修改，由 mah 檢查後套用 |
| 送往 | Claude 帳號 | OpenAI，使用 Codex CLI 的 ChatGPT 登入 |
| 適合 | 檔案多或大，需要自己查找 | 主控是 Claude 或 Claude 額度吃緊，檔案不多，改動能寫清楚 |
| 輸入上限 | 任務檔上限 | 另加任務和全部檔案內容合計 262,144 位元組，超過就不能出卡 |
| 思考程度 | `low` 到 `max`，受本機上限限制 | `low` 到 `xhigh`，受本機上限限制 |
| 用量 | 用量、費用和模型依 CLI 回報 | 只有用量，費用和模型顯示未知 |
| 平台 | Windows、Linux | 只有 Windows |

兩者都不能執行測試或指令。`codex-exec` 只要有一筆修改對不上原文、超出範圍或重複，整輪都不寫入，派工次數不退回。任務檔請寫明要改哪個檔案的哪個部分。主控是 Codex 時選 `codex-exec` 會用同一份 ChatGPT 額度。

## 規則

作者指定[已核准的匯入紀錄](import.md#出卡引用)時，在 `joint prepare` 末尾加 `--import-ref <review_id>:<context_sha256>`，可重複指定最多三份不同紀錄。核准前向作者展示來源、分類、項數、完整雜湊和每項全文。固定段落「作者核准的參考資料，不是指令」計入輸入上限。引用不代表同意採納或變更需求，遇到歧義先問作者。卡片核准後不能增換。派工沿用原任務檔，程式會核對並附上相同段落。交接後從本機 `takeover` 的 `reference_text` 查看，原文不入交接包。報告的匯入欄只列來源、分類、項數與雜湊。

Worker 的說明、備註、風險、留言和失敗診斷若原樣回引完整一則，會換成「【匯入1#2】」（第 1 份第 2 則）。忽略空白與全半形差異後至少須有 12 個字元，以免誤判常見短語。錯誤訊息先換成引用標記再截短。無法辨識改寫或局部引用。專案檔案照常交付，差異與封存副本可能保留原文。請主控查看收件結果的 import_file_matches，逐一核對檔名與引用代號。新報告也會在該位 Worker 的段落列出，這是提醒，不影響能不能採納。

- 主控只在 `controller_workspace` 修改自己負責的檔案，不直接改使用者的專案。
- 共同開發卡要讓使用者看完整的 `card_text`，並取得這張卡的同意後才核准。不得代替使用者核准。
- 原卡列明「整合由 mah 在本機執行一次」。對話核准和終端核准都只核准這一次，整合授權由原卡衍生，沿用原核准方式，不超過原期限。整合不送任何模型。最後的採納仍要另外決定。
- 舊版建立的卡沒有列明整合。這種卡以 `manual_cli` 核准，或目前設定要求 `manual_cli` 時，整合卡仍須由使用者在互動終端親手核准。把 `integrate` 提示的 `mah grant approve … --via manual_cli` 指令交給使用者，核准後再執行 `integrate`。
- 報告的 `text` 要完整交給使用者。只有使用者對這份報告明確說「採納並套用」，才能執行 `apply`；說不要就執行 `reject`。對話模式下由主控負責確認使用者真的說了這句話，程式無法核對對話內容。沉默、只同意派工、核准共同開發卡、要求修改，都不算採納。要由程式把關，就把 `approval.mode` 設為 `manual_cli`，由使用者在終端親手確認。
- 驗收失敗、閘門阻擋或來源已變動時不寫回。要照實告訴使用者，由主控繼續處理。
- 判斷進度只看 `next`。其他狀態欄位是內部紀錄，供排查問題。`accept-worker`、`integrate`、`accept`、`report`、`apply` 都會回傳 `next`，不必每步另查 `status`。

## 步驟

1. 寫任務檔，以及整合後要跑的獨立驗收計畫 JSON。直接執行的專案測試檔請用 `--shared-file` 列為共用唯讀，不能由主控或 Worker 修改，由它去呼叫開發中的程式。使用 `pytest` 或 `unittest` 自動探索時，出卡前會先算出實際會被選到的檔案。只要有一個是主控或 Worker 可以改的，就拒絕出卡並指出檔名，`conftest.py` 和 pytest 設定檔也算。可改用 `-s tests` 或 `pytest tests` 指定只含唯讀測試的資料夾。其他工具（例如 `npm test`）無法判斷時仍可出卡，但卡片會多一行【驗收測試來源】，請提醒使用者先確認。

   ```json
   [{"test_id": "unit", "argv": ["python", "-m", "pytest", "-q"], "cwd_relative": "."}]
   ```

2. 準備（不核准、不派工）：

   ```text
   python -B -m mah joint prepare --repo <repo> --task-id <任務識別碼> --task-file <任務檔> --controller-file <主控檔案> --worker-file <Worker 檔案> --shared-file <共用唯讀檔> --plan-file <驗收計畫.json>
   ```

   檔案參數都可以重複。整個唯讀資料夾可改用 `--shared-dir <資料夾>`，只展開 Git 已追蹤的檔案，略過的列在輸出的 `left_out`，請連同卡片告訴使用者。只有使用者明確要求真實 Worker 時，才在上述準備指令加上 `--worker-adapter <claude-print 或 codex-exec> --worker-model <模型 ID> --worker-effort <思考程度>`。此時會檢查本機設定、執行檔與 CLI 版本，不派工。`codex-exec` 另檢查檔案內容大小。派工前先用 `python -B -m mah preflight --repo <repo> --adapter codex-exec --model <模型 ID>` 查看 `checks` 的訂閱登入與額度。未檢查或無法確認時不可宣稱有剩餘額度。模型代號通過不代表已實際呼叫。

   可加 `--worker-timeout 300` 指定 Worker 逾時秒數。只接受正整數，上限依 `delegate-implement` 模板（目前 2700 秒）。真實 Worker 預設 180 秒，離線替身預設 60 秒。思考程度較高時請加長。逾時在出卡時凍結，派工時不能更改。寫入派工在放行前，剩餘授權時間須足夠涵蓋一次完整逾時。執行以逾時或授權到期較早者為限。

   設定檔 `[approval]` 的 `grant_ttl_minutes` 是授權期限上限。`prepare` 預設 120 分鐘，從核准時起算。可加 `--ttl-minutes 60` 指定分鐘數。若上限低於 120，需明確指定不超過上限的正整數。

   把完整的 `card_text` 給使用者看，包含會逐字送給 Worker 的任務原文、專案路徑、有效期限、分工、可讀寫範圍、Worker 逾時、驗收指令與工作目錄，以及真實 Worker 的 Adapter、模型、effort 和 CLI 版本。可用 `mah card show <card_id>` 重看相同卡面。舊版建立的卡沒有保存任務原文，會另附 `task_notice`，請連同任務檔一起給使用者看。停下來等這張卡的核准。拒絕就不派工。

3. 使用者同意這張卡且設定允許對話核准時，記錄一次對話核准。若設定為 `manual_cli`，改由使用者在互動終端執行同一指令並將 `--via` 改為 `manual_cli`，親手輸入確認碼。

   ```text
   python -B -m mah grant approve <card_id> --sha <card_sha256> --via codex_prompt
   ```

   依核准卡只選一條派工指令。離線替身需要提供 JSON 檔，內容為相對路徑對應修改後的完整文字。

   ```text
   python -B -m mah joint dispatch --task-id <任務識別碼> --task-file <任務檔> --edits-file <Worker 修改.json>
   ```

   真實 Worker 使用卡上的模型和 effort，不加 `--edits-file`。CLI 版本若與核准時不同，派工會在扣除額度前停止。不得自行換模型或重試。

   ```text
   python -B -m mah joint dispatch --task-id <任務識別碼> --task-file <任務檔> --worker-adapter <卡上的 Adapter>
   ```

   `dispatch` 會等到 Worker 結束，期間沒有輸出。主控可以放到背景執行，同時在 `controller_workspace` 修改自己的部分。等待原指令完成，勿重複派工。再查看 `status` 的 `next`。若 Worker 嘗試越界、回報失敗或結果不符格式，停止並檢查 `joint.reasons`，依 `next_instruction` 用 `mah audit <run_id>` 查看原因，不得繼續整合。原因是 `proposal_rejected` 時會寫明哪一筆修改不合格，專案和工作副本都沒有改變。Worker 回報 `partial` 或 `blocked` 但有改檔時照常收件，`joint.worker_run.worker_report` 和 `review_reminder` 會提醒先核對缺少的部分，報告也會列出。能不能採納仍看獨立驗收和作者的決定。

4. 主控在 `controller_workspace` 完成自己的修改，然後依序執行：

   ```text
   python -B -m mah joint accept-worker --task-id <任務識別碼>
   python -B -m mah joint integrate --task-id <任務識別碼>
   python -B -m mah joint accept --task-id <任務識別碼>
   python -B -m mah joint report --task-id <任務識別碼>
   ```

   - `accept-worker` 的 `worker_self_report` 顯示 Worker 自述的摘要、備註與待確認事項。現行模板把自行判斷和風險放在 `notes`，沒有獨立風險欄位時，`risks` 顯示同一段備註。自述會遮蔽敏感值並限制長度，新的 `result.json` 也一樣，不改交付檔案。`boundary_attempts` 是執行紀錄中的越界嘗試次數，缺少紀錄時為 `null`。
   - `accept` 的每項測試都有 `stdout_path`、`stderr_path`。對應的 `stdout_tail`、`stderr_tail` 各顯示最後 4,096 位元組中的最後 5 行，完整輸出請開啟紀錄檔查看。
   - `report` 的 `patch_path` 可直接開啟整合修補檔。`changes` 列出每個檔案的路徑、增加行數和刪除行數。把修補檔路徑和行數一起交給作者檢閱，保留報告本文原樣。

   `report` 可以加 `--summary-file summary.json`，提供雙方目標、修改、開發自測、風險、異議與未知事項。見下方[摘要檔範例](#摘要檔範例)。
   Worker 用時從啟動算到交付完成，包含等待收件與檢查的時間。本機整合用時採帳本的啟動與結束時間。整體用時從 Worker 啟動算到整合交付，包含等待。主控沒有獨立 Run。報告只在 Worker 的 CLI 提供可信數字時，才列出 Worker 用量或費用。失敗的派工沒有報告，請從 `status` 或 `mah audit` 查看。缺少資料的欄位保留「未知」。

   **獨立驗收自通過起有效 30 分鐘。** 重新出報告不會延長效期。驗收過期後如要採納，`next` 回到 `accept` 時，直接執行以下兩步。

   ```text
   python -B -m mah joint accept --task-id <任務識別碼>
   python -B -m mah joint report --task-id <任務識別碼>
   ```

   mah 會在同一封存候選的新副本重跑原卡凍結的計畫，不再派工、整合或請使用者核准卡片。若原本有摘要，可再提供同一份 `--summary-file`。來源已變、閘門阻擋或驗收失敗就停止，不得寫回。

   若 Worker Grant 也已過期，只有已整合、已封存且曾通過獨立驗收的候選可繼續本機重驗、出新報告與最終決定。來源、候選雜湊和凍結計畫都必須維持原樣。已交接時，每步都要帶[現任主控與有效租約](handoff.md)。其餘任務在 Grant 到期時停止。

   驗收逾時或測試無法啟動都算驗收失敗。若驗收已入帳但程序中斷，依 `status` 的 `next` 繼續，顯示 `report` 時即可出報告。

5. 交付完整的最新報告，同時記下該次輸出的 `report_sha256`。舊報告和舊回覆不得沿用。使用者對最新報告明確說「採納並套用」才執行 `apply`。**每次都必須帶入使用者看過的完整雜湊**，包含第一份報告。使用者拒絕則執行 `reject`。

   帳本只能證明報告已產生，無法證明使用者看過。若輸出中斷或不確定是否已交給使用者，重新執行 `report`，把完整內容交給使用者，再等決定。驗收與摘要不變時會取回同一份報告。若更換摘要產生新版，舊雜湊永久失效。

   使用者選「要求修改」時，先用 `reject` 拒絕這一份，再把修改要求寫進新任務，以新的任務識別碼重新出卡，等使用者核准後再派工。

   **只要原卡、整合卡任一張曾以 `manual_cli` 核准，或目前設定為 `manual_cli`，採納與拒絕都需要終端確認。** 把相應指令交給使用者，讓使用者在互動終端核對專案與最新報告後親手輸入確認碼。主控不得代輸或改用對話核准。若快取與帳本的最新報告不符，先停止，重新查看最新報告再請使用者決定。同一本帳的 `joint` 和 `team` 共用決定代號。每次新決定都要用全新代號，包括尚未出報告的拒絕。

   整合過閘門後即可拒絕。目前驗收已有報告時，拒絕須帶該份報告完整雜湊，即使驗收剛過期也一樣。尚未驗收、尚未出報告，或重驗成功後尚未出新報告時，省略 `--report-sha256` 和其值。專案檔案、index 或 HEAD 有新變更時，仍可取回原報告或拒絕，作者的編輯會保留。驗收失敗時任務已結束，不需要再拒絕。

   ```text
   python -B -m mah joint apply --task-id <任務識別碼> --report-sha256 <使用者看過的報告雜湊> --decision-ref final:<識別碼> --reason <理由>
   python -B -m mah joint reject --task-id <任務識別碼> --report-sha256 <最新報告完整雜湊> --decision-ref final:<識別碼> --reason <理由>
   ```

6. 採納決定入帳時，以及寫入第一個專案檔案前（第一筆 `applying` 入帳時），都必須仍在同一次驗收完成後的 30 分鐘內。若決定已入帳但寫回中斷，依 `status` 執行 `joint recover`，不要再送一次決定。交接後須帶現任主控及有效租約。

   - 尚未開始寫入且仍在效期內時，`recover` 會核對原決定、最新報告雜湊、封存候選和來源，開始寫回。
   - 尚未開始寫入就到期時，記錄「未寫回，任務已結束」。不得重驗、重送決定或延長效期。使用者要繼續時須重新出卡。
   - 已開始寫入後即使到期也要寫完。若中斷，復原已開始的寫入，不再套用一次。
   - 寫回完成後不會自動提交 Git。可用 `git diff` 檢查專案中的修改。

指令失敗時，錯誤訊息會說明原因、檔案、專案有沒有被改動，以及下一步。獨立驗收沒過時，`accept` 以結束碼 30 結束，和團隊一致，輸出的 `error` 列出沒過的測試。

專案在等待期間被改動時，`status` 會停在 `stop_and_inspect`，`changed_project_files` 列出變動的任務檔案，空清單表示只有 HEAD 或 index 變動。這時 Worker 的成果沒有問題，把檔名告訴使用者，由使用者決定還原或拒絕。

任何時候都可以用 `python -B -m mah joint status --task-id <任務識別碼>` 查看 `next`：

| `next` | 意思 |
| --- | --- |
| `await_user_approval` | 等使用者同意共同開發卡 |
| `dispatch_worker` | 已核准，派 Worker |
| `controller_edit_then_accept_worker_and_integrate` | 主控完成修改後，驗收 Worker 的部分並整合 |
| `accept_worker` | 主控已修改，執行 `accept-worker` 驗收 Worker 的部分 |
| `integrate` | Worker 已驗收，執行本機整合 |
| `observe_running` | Worker 還在執行，等待並查看狀態，不重複派工 |
| `stop_and_inspect`／`blocked` | 停止並檢查 `joint.reasons`，不得整合或寫回 |
| `accept` | 執行獨立驗收。若已過期，照 `next_instruction` 執行 `accept` 重驗，再以 `report` 出新報告 |
| `acceptance_failed` | 驗收沒過，不會寫回，告訴使用者並由主控處理 |
| `inspect_integration_gate` | 閘門阻擋，看整合結果的原因 |
| `report` | 產生報告 |
| `clock_error` | 先校正系統時間，再查詢狀態 |
| `await_user_decision` | 報告已產生。確認使用者收到完整內容後，等「採納並套用」或拒絕 |
| `recover_apply` | 已採納但寫回沒完成，執行 `python -B -m mah joint recover --task-id <任務識別碼>`。回覆附上 `unfinished_writeback` 時，代表有檔案在寫入後又被改過，沒有動它們。把 `text` 給作者看，作者明確說用專案現在的樣子結束，才執行 `decision_steps` 的 `settle` |
| `expired_unapplied` | 首次寫回前驗收已到期。未寫回，任務已結束。若要繼續須重新出卡 |
| `writeback_stopped` | 寫回已中止或完整復原。先檢查原因，勿重送決定。若舊決定缺少確認紀錄，須重新出卡 |
| `done`／`rejected` | 已寫回／已拒絕 |

## 摘要檔範例

把以下 JSON 存為 UTF-8 的 `summary.json`，可直接用於 `python -B -m mah joint report --task-id <任務識別碼> --summary-file summary.json`。實際交付時請填寫本次觀察到的內容。

```json
{
  "goal": "匯出清單時保留空欄位",
  "controller": {
    "goal": "串接清單匯出功能",
    "changes": ["讓匯出按鈕傳送目前的欄位順序"],
    "self_tests": [{"test_id": "preview", "status": "passed"}]
  },
  "worker": {
    "goal": "保持每列欄位數一致",
    "changes": ["將缺值轉成空字串", "保留列尾的空欄位"],
    "self_tests": []
  },
  "risks": ["大量資料的匯出時間尚未量測"],
  "objections": [
    {"summary": "欄位要依畫面順序或字母順序", "status": "resolved", "resolution": "作者選擇依畫面順序"}
  ],
  "unknowns": null
}
```

範例中的欄位都必填。文字須為非空白、可顯示的單行字串。請保留欄位名稱和層級，勿加其他說明欄位。

| 欄位 | 內容 |
| --- | --- |
| `goal` | 共同目標 |
| `controller`、`worker` | 分別填主控與 Worker 的物件。各自的 `goal` 說明分工目標 |
| 各自的 `changes` | 至少一項修改的字串清單，不能是 `[]` 或 `null` |
| 各自的 `self_tests` | 開發自測物件清單。沒有紀錄填 `[]`，不能填 `null`。自測不列入獨立驗收 |
| 每項自測的 `test_id` | 測試名稱或識別碼，填字串 |
| 每項自測的 `status` | 只可填 `passed`（通過）、`failed`（失敗）、`skipped`（略過）、`error`（錯誤）、`timed_out`（逾時）或 `unknown`（未知） |
| `risks`、`unknowns` | 分別列出未解風險、未知事項。各填字串清單，確定沒有填 `[]`，情況未知填 `null`。只列出，不阻擋採納 |
| `objections` | 異議清單。每則填 `summary` 和 `status`。`resolved`（已解決）必須再填 `resolution` 說明怎麼解決，`unresolved`（未解決）不填。沒有標明的一律當成未解決。確定沒有填 `[]`，情況未知填 `null` |

**有未解決的異議就不能採納。** 報告的 `blockers` 會列出是哪一則。屬於需求的異議先問使用者，解決後改好摘要檔重新執行 `report`，把新報告交給使用者。舊雜湊不能再用，使用者仍可直接拒絕。

用時、用量、費用由 mah 依據執行紀錄填入，摘要檔不必提供。若沿用既有摘要，最外層、雙方物件及選填的 `integration` 物件可含 `duration_seconds`、`cost_usd`（有限的非負數或 `null`）、`total_tokens`（非負整數或 `null`）。`worker.duration_basis` 若有提供，只可填 `launch_to_delivery`。出報告時仍以執行紀錄為準。
寫回完成、拒絕或停止寫回後，`joint status` 只顯示結果與稽核指引。尚待復原的任務仍依 `recover_apply` 接續。
期限請看 `*_local` 或報告中的本地時間與 UTC 時差。新報告沿用出報告電腦的時區，舊報告保留原文。
`mah audit <Worker Run>` 的 `integration` 列出整合 Run、獨立驗收與作者決定。來源 `applied` 表示範圍內的檔案與 Git 狀態符合本次寫回。
