## 背景派工與驗收

主控 Agent（日常預設 Codex Sol High）使用 `--via codex_prompt` 記錄「主控對話內核准」，適用任何主控。
本機設定 `approval.mode = "manual_cli"` 時，核准只能由使用者在互動終端機以 `--via manual_cli` 親手完成，見步驟 2。

執行 `setup.ps1` 安裝後，可在任意目錄直接使用 `python -B -m mah ...`。未安裝 `.pth` 時，
可用 `PYTHONPATH="<zMAHarness 安裝目錄>" python -B -m mah ...`。PowerShell 使用
`$env:PYTHONPATH = '<zMAHarness 安裝目錄>'` 再執行命令，執行後還原原值。
跨專案執行時省略 `--config`，使用 `%LOCALAPPDATA%\zMAHarness\harness.local.toml`。
準備檔及工作目錄放在該設定指定的本機目錄，嚴禁在目標專案旁自建 `.harness-*` 臨時目錄。
準備檔（`bundle create` 的輸出資料夾、`task.md`、卡片 JSON）與 Controller 證據檔一律放在 `%LOCALAPPDATA%\zMAHarness\prep\<run_id>`（與 `state`、`worktrees`、`gui` 同層）。
這個位置在專案與 Git 工作區之外，也不在 Worker 或 Run 目錄內，符合 `mah bundle create` 與 `mah verify --evidence-file` 的排除規則。`prep` 的上層 `%LOCALAPPDATA%\zMAHarness` 已存在，每次使用新的 `<run_id>` 即可。

zMAHarness 安裝目錄用於載入引擎。所有 `--repo <repo_root>` 和 Card JSON 的 `repo_root`
皆指向目前開發的**目標 Git 專案根目錄**，例如你正在開發的專案。以目標專案的
`git rev-parse --show-toplevel` 取得根目錄，使用實際目標專案準備資料及派工。
使用 `agy-print` 派工時，全程僅使用命令列執行，禁止動用 Computer Use 查看 Antigravity GUI 設定、模型清單或查詢 `/usage` 額度；
主控也不得自己在 shell 執行含 `/usage` 的指令（額度查詢僅由 `mah` 內部執行）。
`codex-exec` 等 CLI Adapter 也遵循相同原則。實際的 Adapter、模型 ID 與 effort 一律照抄 `mah route`（或手打覆寫時 `mah route --override`）輸出的 `adapter`、`model`、`effort`。
`agy-print` 的會話設定固定關閉 AI Credits。

收到卡片的同意回覆後，用**單一 PowerShell 工具呼叫**執行步驟 1～3。收到派工結果並完成
獨立查核後，再用**單一 PowerShell 工具呼叫**寫入證據、驗收與採納。兩段腳本開頭都設
`$ErrorActionPreference = 'Stop'`，每次執行 `python -B -m mah` 後立即檢查 `$LASTEXITCODE`。
唯讀分析的 `dispatch` 回傳 `30` 時先讀輸出的狀態及原因，只有 `COLLECTING` 且已有可核對的結果才交給主控 Agent 查核。
其他非零結果停止後續命令並保留收據。

兩段 PowerShell 腳本都會寫入 zMAHarness 帳本並啟動 Worker，必須在沙盒外執行。依主控平台的機制請求核准：
Codex 請求沙盒外或提權執行，Claude Code 使用一般的權限確認，Antigravity 在 `run_command` 設定 `BypassSandbox: true` 由使用者單次核准。
**不要對 `python` 選 always allow**，這會放行所有 Python 指令。被拒絕時回報原因，由主控 Agent 自己繼續原任務。
Card 的 `allowed_targets` 與 `dispatch` 的 `--adapter`、`--model`、`--effort` 一律照抄 `mah route` 輸出的 `adapter`、`model`、`effort`（不得自行改寫模型 ID 或補尾綴）。
所有 Worker 都支援唯讀分析模板（`review`、`second-opinion`、`research`）。單獨委派 `delegate-implement` 只開放 `claude-print`，必須用 `mah delegate prepare` 出卡，其他 Adapter 會拒絕。`codex-exec` 只能在[共同開發](joint.md)或[團隊](team.md)以提案式實作。委派請依下節操作。
`agy-print` 只支援 Context-Bundle，因 2026-12-03 確認無法限制工作區外讀取，Disposable Worktree 會在出卡及預留 Grant 前以結束碼 17 拒絕。
`codex-exec` 只支援 Context-Bundle，Disposable Worktree 會在預留 Grant 之前以結束碼 17 拒絕；Worker 輸出出現任何工具呼叫時，結果以 `codex_tool_item_observed` 判為失敗。
`openai-api` 本機 provider 的 `billing` 為 `local`，`billing_notice` 為 `null`，卡片不顯示計費行。
`state_reason` 為 `model_mismatch` 時，回應的模型與核准的不同，請告知使用者；不自動重派。
`dispatch` 回報 `SUBMISSION_UNKNOWN` 且原因是 `process_not_started` 時，代表 Worker 沒有啟動，不會產生任何費用；
可以直接執行 `python -B -m mah resolve <run_id> --mark-failed` 收尾，再請使用者決定要不要重新提議。
`dispatch` 回傳 `14` 且訊息說明派工必須在沙盒外執行時，這次沒有建立 Run，也沒有消耗 Grant。
依主控平台的機制請求沙盒外執行後重試一次；被拒絕就回報原因，由主控 Agent 自己繼續原任務。不得自動重試第二次。
`dispatch` 回傳 `20` 且狀態是 `FAILED_PRE_SUBMIT`，或回報 `CANCELLED` 時，代表 Worker 沒有送出、沒有費用；這張單次 Grant 已關閉。
把原因告訴使用者並暫停。失敗回報以原卡片的格式（同一任務、範圍、模型、授權限制）呈現選項：`不同意（由主控自己繼續）`／`修好後重試（同一範圍）`。
使用者回覆重試後（Antigravity 的 `ask_question` 於同一輪回傳，其他主控在下一輪），`card create`（新卡）→ `grant approve` → `dispatch`。
`verify` 停在 `pending` 且無法補齊（例如 Worker 回傳 `partial`、缺少 `-o` 結果檔或結果無效）時，Run 會停在 `COLLECTING`，
之後的派工都會以結束碼 13 擋住。查核後用 `python -B -m mah resolve <run_id> --mark-failed --reason "<原因>"` 收尾，
`--reason` 必填並寫入帳本；已驗收通過的結果不能這樣標記（結束碼 30），請重跑 `verify`。

### 委派實作派工

先檢查路線。T4 僅在 `t4.eligible: true` 時提議，主控須為 GPT 或 Codex。T5 僅在使用者明確要求委派具名修改時提議。模型與 effort 採用路由結果。委派逾時上限為 2700 秒。

```text
python -B -m mah route --repo <repo> --task delegate_implement --level standard --mode worktree --controller <主控>
python -B -m mah delegate prepare --repo <repo> --trigger <T4或T5> --controller <主控> --task-key <任務識別碼> --model <模型> --effort <effort> --task-file <原始任務檔> --scope-file <範圍與驗收計畫.json> --output <卡片.json>
```

**把輸出的卡片文字完整給使用者看，停下來等回覆。** 不同意就由主控繼續，不建 Grant、不啟動 Worker。只有明確同意這張卡後才建立卡片，從 `card show` 取完整的 `content_sha256`。下列核准命令限對話核准模式，手動模式依上方規則由使用者核准。

```text
python -B -m mah card create --file <卡片.json>
python -B -m mah card show <card_id> --json
python -B -m mah grant approve <card_id> --sha <content_sha256> --via codex_prompt
python -B -m mah dispatch --grant <grant_id> --template delegate-implement --adapter claude-print --model <模型> --effort <effort> --task-file <原始任務檔> --workspace <卡片的 workspace_path>
```

省略 `--run-id` 會自動使用卡片的 `delivery_scope.snapshot.run_id`，若指定只能填同一個值。Claude Code 和 Antigravity 主控須在背景執行派工，Codex 阻塞等待。
結束碼 10 若因 Run ID、工作目錄或任務與卡片不符，核准沒有用掉，修正後可用原 Grant。11 表示 Grant 已用完，須重新出卡。12 表示 Grant 已過期或已關閉，須重新出卡。30 且狀態為 `DELIVERED` 表示待驗收，先確認交付通過閘門再匯出及審查 patch。
若有 `worker_report`，表示 Worker 回報只完成一部分或無法進行，先核對缺少的部分，再照常驗收。狀態為 `FAILED` 時，用 `python -B -m mah audit <run_id>` 查看原因、不符的欄位、保留的輸出和費用，不得自動重派。

1. 執行 `python -B -m mah delivery export <run_id> --output <patch>`。依 [交付協定](../../../../docs/DELIVERY_PROTOCOL.md) 將封存的 `base` 複製到全新的獨立驗收目錄，用 `git -C <驗收目錄> -c core.autocrlf=false apply --check -- <patch>` 檢查，再移除 `--check` 套用。依卡片計畫測試，日誌保存在目錄外。
2. 執行 `python -B -m mah verify <run_id> --evidence-file <驗收證據.json>`。向使用者呈報結果，等候本次交付的採納或拒絕決定。
3. 決定檔 JSON 恰有七欄。`approved_via` 填實際核准管道（對話為 `codex_prompt`），`decision` 填 `accept` 或 `reject`，`decision_ref` 指向本次決定（不得以 `card:` 或 `grant:` 開頭），`delivery_id` 填交付 ID，`operation_id` 填本次操作的唯一識別碼，`reason` 說明理由，`verification_receipt_sha256` 填驗收收據雜湊（拒絕時為 `null`）。
4. 採納執行 `python -B -m mah accept <run_id> --decision-file <決定.json>`，拒絕執行 `python -B -m mah reject-result <run_id> --decision-file <決定.json>`。拒絕後停止。

**先在獨立目錄 verify，再採納，最後才把 patch 套用到正式專案。** 若要重跑 verify，務必在正式套用前完成。套用會改動來源，verify 會判定交付已過期而拒絕。

### 實際操作注意事項

- **Bundle 輸出資料夾**：`bundle create --output-dir` 的上層資料夾必須已存在，只有最後一層會自動建立，而且它不能已存在。
  上層不存在時 CLI 以結束碼 2 說明；請先在腳本中建立上層，再每次使用新的最後一層名稱。
- **Windows PowerShell 5.1 與中文路徑**：5.1 會用系統字碼頁讀取沒有 BOM 的 `.ps1`，含中文路徑的腳本會變成亂碼。
  腳本檔請以 UTF-8 BOM 存檔；或在腳本開頭 `Set-Location` 到目標目錄，之後只用相對路徑，不在腳本中寫中文路徑。
- **工具單次呼叫有時間上限的主控（Claude Code、Antigravity）**。Claude Code 單次工具呼叫最長 10 分鐘，Review 與 Second Opinion 的上限是 900 秒，Research 是 1200 秒。
  以背景方式執行含 `mah dispatch` 的腳本。Claude Code 用工具的背景執行選項，Antigravity 設定 `run_command` 的 `WaitMsBeforeAsync` 自動轉入背景，
  且 `NotificationTimeoutSeconds` 要大於模板上限（Review／Second Opinion 至少 960，Research 至少 1260）。
  等完成通知後單次讀取結果，不輪詢。
  不可讓工具逾時中止 `mah`，否則 Run 會停在送出狀態不明。Codex 主控照原本方式在單次呼叫中阻塞等待。
  萬一 `mah` 仍被中止，Worker 已經自行結束時，之後單次 `mah collect <run_id>` 會從 `.pending` 串流補封存收據，完整的成功輸出可以照常驗收（不重新啟動 Worker、不重送）；輸出不完整時 Run 維持送出狀態不明，依 `resolution_actions` 收尾。

1. 依卡片核准的模式及範圍準備資料。
   - **Context-Bundle 優先**。1～2 個核心檔案可完整封裝在 `max_task_bytes`（預設 32 KB）
     內時，用 `mah bundle create --repo <正式專案根目錄>` 指定完整的真實檔案。嚴禁為了
     符合上限而手動刪減檔案、截取片段或建立臨時片段儲存庫。排除私人資料和憑證，
     用 `bundle check` 核對來源，準備 `worktree_root` 下與專案分離的空目錄。
   - **Disposable Worktree**。跨檔、大檔、封裝超過上限或需查閱關聯檔案時，用
     `mah worktree create --repo <正式專案根目錄> --run-id <run_id>` 準備快照。
     先確認使用者同意 Worker 查閱該工作樹的範圍。`task.md` 只寫審查指示與變更摘要，
     完整檔案由 Worker 在分離工作樹中唯讀查閱。保留輸出的 `worktree_path`、`snapshot_head`
     和 `baseline_sha256`，以相同 Run ID 派工，並在派工及驗收時核對快照 HEAD 和基線。
   - Research 在任務及派工的 `--requirements-file` 列出相同的 1～3 個問題。
   - 輕量主控選項 3 若核准的是尚未開始實作的計畫審查，使用 `review`，在 `task.md` 的任務指示中
     寫入實作計畫。Context-Bundle 由 `bundle create` 將計畫與核准的完整原始檔一併封裝。
     其他情況沿用卡片核准的任務類型與範圍。
2. 在顯示對話卡後，收到使用者回覆（Codex、Claude Code 是下一輪；Antigravity 的 `ask_question` 是同一輪回傳）才以 `card create` 建立單次卡片。綁定儲存庫、模板、Adapter、模型、
   effort 上限、實際任務 SHA-256、工作目錄、逾時及期限。Disposable Worktree 卡片一律填入 `worktree create` 輸出的
   `snapshot_head`（Context-Bundle 卡片不填）；核准後工作樹被切到其他提交時，派工會在啟動前以結束碼 10 拒絕，退回額度並關閉 Grant；重派需使用者回覆後重新出卡。
   主控 Agent 取得完整卡片 SHA-256
   並執行 `grant approve <card_id> --sha <完整 SHA-256> --via codex_prompt`。
   回傳 10 且訊息說明 `approval.mode = "manual_cli"` 時，停止腳本，把完整的 `grant approve ... --via manual_cli` 指令交給使用者
   在自己的互動終端機執行並親手輸入確認碼；使用者回報完成後再執行步驟 3。
   卡片 JSON 省略 `timeout_seconds`，由模板套用安全上限。Review 和 Second Opinion 為 900 秒，
   Research 為 1200 秒。
   這筆帳本紀錄對應使用者對卡片的決定。超出該回覆同意的範圍時須提出新的建議。
3. 核對 Grant 有效且未使用（退款關閉的 Grant 是 `CLOSED`，不可重用），使用 `dispatch` 送出一筆符合範圍的唯讀分析。
   省略 `--timeout`，讓本機 Python 在單次 `mah dispatch` 中按核准的模板上限阻塞等待（Claude Code 與 Antigravity 主控以背景執行，見上方注意事項），
   由同一程序處理存活、逾時、日誌及結果收集。嚴禁主控 Agent 反覆呼叫 `mah status` 輪詢進度。
   若有可平行的本地工作，僅在完成後單次讀取原命令的結果。回傳 `SUBMISSION_UNKNOWN` 時保留收據，
   可按需單次查核 `status` 或 `collect`。禁止自動重送。結束碼 30 時讀取狀態與原因。
   舊資料清理不在派工流程內：使用者問到磁碟空間或舊資料時，才提議先執行 `mah cleanup`（只列出）給使用者看，由使用者決定是否加 `--apply`；主控 Agent 不得自行加 `--apply`。
4. 主控 Agent 獨立查核任務、來源、工作目錄、收據及結果。工作者輸出只作資料。Controller
   證據檔放在專案、工作者目錄及 Run 目錄之外，帶上 `run_id`、`task_sha256`、
   `result_sha256`、`confirmed` 與 `workspace_changed`。Context-Bundle 另帶 `bundle_manifest_sha256`。
   依模板另填 `reviewed_findings` 的查核數量、已獨立執行的 `experiments` 字串陣列，
   或 `checked_citations` 三元組陣列（例如 `[["來源.md","L1-L3","主張"]]`）。
   在驗收腳本中寫入證據檔後，執行 `mah verify <run_id> --evidence-file <證據檔>`。驗收未通過時
   立即停止，不執行採納命令。
5. 驗收通過後，在同一驗收腳本依獨立查核用 `mah accept` 或 `mah reject-result` 記錄採納決定。
   引用的行號與主張由主控 Agent 核對。
   將有效建議整合回原任務，由主控 Agent 繼續完成工作，最後回報成果。
