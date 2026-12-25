# zMAHarness 操作規格、上限與驗收紀錄

本文件收納從 [README.md](../README.md) 移出的完整名詞、Worker 環境與驗收紀錄、模型目錄與額度快取、舊資料清理、隔離自測、遮蔽上限、報告與稽核規則。同一條規則以此處（或對應的 `docs/`／Skill `references/` 文件）為準。

## 目錄

- [名詞表](#名詞表)
- [Worker 環境細節與驗收狀態](#worker-環境細節與驗收狀態)
- [模型目錄、本機覆寫與額度感知](#模型目錄本機覆寫與額度感知)
- [派工稽核](#派工稽核)
- [舊資料清理規則](#舊資料清理規則)
- [隔離自測環境與移除](#隔離自測環境與移除)
- [團隊卡與驗收專用檔案](#團隊卡與驗收專用檔案)
- [分行遮蔽與摘要上限](#分行遮蔽與摘要上限)
- [收件、整合與任務忙碌等待](#收件整合與任務忙碌等待)
- [報告、稽核與實作模型對照](#報告稽核與實作模型對照)
- [路徑、沙盒與進階設定](#路徑沙盒與進階設定)
- [路線圖與既有安裝相容](#路線圖與既有安裝相容)

---

## 名詞表

| 名詞 | 意思 |
| --- | --- |
| 作者 | 決定是否核准卡片、回答需求歧義、以及最後決定「採納並套用」或「拒絕」的人。 |
| 主控 | 作者平常對話的 AI Agent（Codex Desktop、Claude Code 或 Antigravity）。負責原任務、提出協作建議，並獨立驗收 Worker 的結果。 |
| Worker | 被派工的另一個模型，經由本機 CLI（`agy`、`claude`、`codex`）執行；可做唯讀分析，或經作者核准後在隔離副本進行委派實作、共同開發與團隊開發。 |
| Adapter | zMAHarness 啟動某一種 Worker CLI 的模組：`agy-print`（Gemini）、`claude-print`（Claude）、`codex-exec`（GPT）、`openai-api`（本機 API）。 |
| 卡片 | 主控向作者顯示的協作建議或開發卡，列出模型、任務與範圍，等作者核准。 |
| Grant | 作者同意一張卡片後產生的授權紀錄，綁定範圍與派工次數。 |
| Run | 一次派工。每個 Run 有自己的 Run ID、收據與結果。 |
| 帳本（Ledger） | 本機 SQLite 資料庫，記錄卡片、Grant、Run 與驗收狀態。 |
| T1～T5 | 主控提出協作建議的五種觸發條件：T1 同一錯誤多次修正仍失敗；T2 變更觸及高風險路徑且差異行數多；T3 需要大量閱讀但產出很小；T4 主控額度使用率偏高；T5 作者主動要求協作。門檻在本機 TOML 的 `[triggers]`。 |

---

## Worker 環境細節與驗收狀態

### Worker CLI 安全邊界與登入規則

- **Gemini Worker（`agy-print`）**：從 [Google 官方文件](https://antigravity.google/docs/install?tab=cli) 安裝 Antigravity CLI（`agy`），並使用個人 Google AI Pro 訂閱登入。可用的模型分級與帳號實際可用清單以 `python -B -m mah models` 為準。`gemini-pro-orchestrator-` 開頭的 Orchestrator 模型會自行派出子代理，`--settings` 的 deny 規則能否約束子代理尚未驗證，zMAHarness 一律拒絕（出卡與派工皆為結束碼 2）。CLI 會話固定停用 AI Credits。
- **Claude Worker（`claude-print`）**：以 `npm install -g @anthropic-ai/claude-code` 安裝 Claude Code CLI，再執行 `claude auth login`（或執行 `claude` 依畫面）以 Claude 帳號登入。zMAHarness 啟動 Worker 時不傳入任何 API 金鑰變數（移除所有 `ANTHROPIC_` 開頭的變數），出卡前也會以 `claude auth status` 確認 CLI 是以 Claude 訂閱帳號登入；未登入、登入已到期，或使用 API 金鑰、`apiKeyHelper`、第三方供應商時都不出卡。在這兩項檢查下，Worker 會使用你的 Claude 訂閱，跟你平常使用 Claude 共用同一份用量上限；實際計費仍以 Anthropic 的帳號設定為準。你自己在終端機執行 `claude` 時不受這些檢查保護。殘餘風險：使用者層級的 `~/.claude/CLAUDE.md` 與 `~/.claude/settings.json` 裡的 hooks 等使用者設定仍會載入 Worker，無法以參數關閉；請保持這些設定不含會寫檔、連網或改變指示的內容。zMAHarness 只啟動套件內的原生 `claude.exe`，不經由 npm 的 `claude.cmd` 轉呼。
- **GPT Worker（`codex-exec`）**：以 `npm install -g @openai/codex` 安裝 Codex CLI，再執行 `codex login` 以 ChatGPT 帳號登入。zMAHarness 啟動 Worker 時不傳入任何 API 金鑰變數（移除所有 `OPENAI_` 開頭的變數，以及 `CODEX_HOME` 以外的 `CODEX_` 變數），出卡前也會以 `codex login status` 確認 CLI 是以 ChatGPT 帳號登入；未登入或以 API 金鑰登入時都不出卡。在這兩項檢查下，Worker 會使用你的 ChatGPT 訂閱，跟你平常使用 Codex 共用同一份用量上限（`codex-exec` 與 Codex Desktop 共用同一份 ChatGPT 額度，Desktop 用完時 Worker 也會失敗）；實際計費仍以 OpenAI 的帳號設定為準。執行期間只要 JSONL 出現工具項目，該次結果一律判為不可驗收。唯讀分析時 `codex-exec` **只支援 Context-Bundle**；共同開發與團隊開發時以提案式實作（由模型提出修改、mah 檢查後套用）。GPT code-mode 模型可能看見 `functions.exec`、`functions.wait`，兩者的執行端必須停用。每次派工前都會自動探測工具宣告，新版 CLI 註冊的未知工具會被拒絕。帳號實際可用的 GPT 模型與思考程度以 `python -B -m mah models` 為準（探測細節見 [Adapter 說明](ADAPTERS.md#codex-exec)）。若 Codex 日後提供正式零工具入口，將改用該入口。Codex 仍可能載入全域 `AGENTS.md` 或在正式執行時刷新模型目錄，詳見 [Adapter 說明](ADAPTERS.md#codex-exec)。最後實測版本是 codex-cli 0.169.0（見 [smoke 紀錄](v2/CODEX_SMOKE_TEST.md)）；不鎖定版本，升級後由派工前的功能與工具宣告檢查把關，不合格就拒絕派工。zMAHarness 只啟動套件內的原生 `codex.exe`，不經由 npm 的 `codex.cmd` 轉呼。
- **Worker 執行檔解析**：zMAHarness 只從 PATH 中的絕對路徑尋找 `claude`、`codex`、`agy`，不使用目前目錄或相對路徑下的同名檔案；解析結果位於目標專案、工作樹或 Bundle 目錄內時一律拒絕（結束碼 14）。

### Worker 驗收狀態

| Worker | 驗收範圍 |
| --- | --- |
| Gemini | **歷史驗收紀錄**：T5 觸發作者的實際 Python 專案（表格比對工具）跨專案 Second Opinion，以 Context-Bundle 模式經 `agy-print` 請求 `gemini-3.8-flash-high · high`。主控獨立查核後採納建議，帳本記錄為 `SUCCEEDED`／`ACCEPTED`。**離線測試**：以 Flash Low Review 的去識別化真實收據驗證重收集與 Verifier。當時其他模型與思考程度、Research 模板的真實端到端流程尚未驗收；當時 Disposable Worktree 已由 Claude（`agy-print`）驗收，現已停用於該 Adapter。Flash 已從 agy 帳號下架，由 Hydrogen 接替。Hydrogen low 已真實派工驗收（2026-12-03，`agy` 1.5.16）。 |
| Claude（`agy-print`） | **真實派工已驗收**：`claude-sonnet-5-5-medium`，Disposable Worktree，Review，`SUCCEEDED`／`ACCEPTED`（2026-11-18），審查對象是 zMAHarness 本身。**Disposable Worktree 已停用（2026-12-03 安全實測）**。agy 搭配 Claude 時會在 JSON 前面加上說明文字，自 `28d8a9a` 起允許這種輸出。 |
| Claude（`claude-print`） | **真實派工已驗收**：作者的實際 Python 專案（表格比對工具），`sonnet · medium` 與 `opus · medium`。兩筆皆為 Context-Bundle Review，`SUCCEEDED`／`ACCEPTED`。Opus 於 2026-11-15 驗收，Worker 回報的模型為 `claude-opus-5-5`。<br>Windows 上的 T4、T5 委派實作各完成一次實機驗收與採納。主控為 Codex，Worker 為 Claude Code CLI `2.1.336`（`sonnet`、effort `low`）。T4 依 ChatGPT `app_server` 快取快照判斷資格，主控提議後由作者採納。實驗時在本機調低了 `t4_codex_used_percent`，正式預設的 70% 尚未在實機觸發。被拒的卡與同家族卡均未建立 Grant，也未啟動 Worker。單次 Grant 用完後，即使換新 Run ID 仍被拒絕。採納前已在獨立目錄驗收，T4 不成立時 T5 仍可完成。來源未變時重跑 `collect` 與 `verify`，結果不變。全檔使用 CRLF 時保留 CRLF，混用換行時可能整檔轉成 LF，這些差異會計入變更行數，超過上限就會被閘門拒絕。建議出卡前先統一換行。<br>實機驗收過的負例涵蓋工作區外路徑（含 UNC、裝置路徑、8.3 短名、junction／symlink）的讀寫、存取來源 repo 的 `.git`、替代資料流（ADS）、提示注入、父程序 API 金鑰不外流、中斷、高風險 finding 被安全閘門擋下，以及主控拒絕交付。Windows 的逾時只有自動化測試覆蓋。Linux 已在 WSL2 Ubuntu 26.04（ext4、Linux 原生 Claude Code `2.1.336`、`sonnet`、effort `low`）實機驗收：具名檔案編輯、工作區外的讀取與新建檔案被拒、單次核准、封存交付與獨立驗收、高風險 finding 被安全閘門擋下，以及中斷與逾時後程序樹清空。其他 Linux 發行版尚未驗證。 |
| GPT（`codex-exec`） | **真實派工已驗收**：作者的實際 Python 專案（表格比對工具），主控 Claude Code，`gpt-5.6-terra · medium`，Context-Bundle，`SUCCEEDED`／`ACCEPTED`；`gpt-6.2-sol · low` 與 `gpt-6.2-sol · medium`，Context-Bundle，`SUCCEEDED`／`ACCEPTED`（2026-11-19）。GPT 預設建議為 `gpt-6.2-sol`；`gpt-6.1-terra` 改為可指定，它唯一一次真實派工在 900 秒內沒有任何輸出而逾時。唯讀分析只支援 Context-Bundle；共同開發與團隊開發的提案式實作尚未以真實模型驗收。 |
| Terra GUI | 曾以隔離環境實測 V1 檔案交接，V2 正式 GUI 派工尚未驗收。 |
| API Worker（`openai-api`） | LM Studio 已真實驗收（2026-12-02）。雲端 provider 尚未支援。[驗收紀錄](v2/API_SMOKE_TEST.md) |

---

## 模型目錄、本機覆寫與額度感知

- **模型目錄**：由維護者管理的 [`mah/model_catalog.toml`](../mah/model_catalog.toml) 定義模型分級、別名與任務路由；`git pull` 即生效，不必重新同步 Skill。表裡沒有的模型一律視為「未分級」，可手動指定但不會自動推薦。目錄只影響推薦，不影響既有卡片、Grant 與派工授權。執行 `python -B -m mah models` 可查看目錄、帳號實際偵測結果與額度狀態（`--all` 顯示完整未分級清單、`--refresh` 重新查詢）。
- **本機覆寫（`models.local.toml`）**：需要自訂分級或路由參數時，複製範本 [`models.local.example.toml`](../models.local.example.toml) 到 `%LOCALAPPDATA%\zMAHarness\models.local.toml`（與 `harness.local.toml` 同目錄）。本機檔有語法或欄位錯誤時會整份忽略並退回內建目錄，不擋派工；內建目錄中的 `refused` 模型不可被本機取代。
- **額度感知與快取**：僅在出卡（`python -B -m mah route`）、`python -B -m mah models` 與非離線 `.\doctor.ps1` 查詢，且一律採 fail-open（查不到視為 `unknown`，不擋派工）。
  - **GPT**：經 `codex app-server` 的 `account/rateLimits/read` 主動查詢（不推論、絕不使用額度重設券）。
  - **Claude**：由 `mah` 內部以 `Popen` 呼叫 `claude -p "/usage" --output-format json --no-session-persistence` 主動查詢（主控不得自己在 shell 執行 `/usage`），附帶防計費檢查與 CLI 斷路器。
  - **agy**：從帳本與失敗 Run 的 `agy.stderr.txt` 429 收據唯讀推導冷卻，不改帳本 schema。
  - **快取**：偵測與額度快取存在 `state\routing_cache.json`；每次沙盒外 `python -B -m mah dispatch` 完成後會以 best-effort 刷新快取，讓沙盒內的出卡在查不到時仍可沿用 24 小時內尚未重設的 `tight`／`exhausted` 訊號。

---

## 派工稽核

- 忘記團隊任務代號時，用 `python -B -m mah team list` 唯讀列出目前帳本的團隊任務。核對專案、任務代號與主控後，執行該列的 `next_step`。
- `team dispatch` 結束碼 `31` 表示 Worker 執行期間主控已交接。原主控只回報結果與用量，未收件。請由 `handed_over_to` 指定的現任主控用 `takeover` 核對 Run，依提示收件，勿重派。

`python -B -m mah audit <run_id> [--json]` 以唯讀方式查看派工時間軸、各步驟的執行者及證據完整性。預設輸出中文時間軸，加入 `--json` 可取得結構化資料。完整性異常只在輸出中標示，帳本與狀態保持原樣。詳見[派工稽核操作說明](ADAPTERS.md#派工稽核)。

---

## 舊資料清理規則

執行 `python -B -m mah cleanup` 預覽過期的 Run、Disposable Worktree 與共同開發／團隊任務。

- **天數與停用規則**：
  - 共同開發與團隊按整個任務判斷，結束且最後相關事件嚴格超過 `privacy.retain_run_dirs_days`（預設 30 天）才清理。
  - 指令列 `--older-than-days N` 只接受 **1 以上的正整數**；傳入 `0` 或負數會直接以結束碼 2 拒絕，不會將剛結束的項目列為可刪。
  - 設定檔中 `privacy.retain_run_dirs_days = 0` 代表停用清理：預設列出仍可檢視，`--apply` 以結束碼 2 拒絕。
- **預覽與套用**：
  - 預設只列出（JSON），不寫入任何東西。確認清單後加 `--apply` 才會刪除，刪除無法復原。中斷可重跑 `python -B -m mah cleanup --apply`。
  - 保留項目同時回傳英文代碼 `reason`（供程式判讀）與繁體中文說明 `reason_text`。
  - `.\doctor.ps1` 會顯示目前可清理的 Run、Worktree 數量與大約佔用空間（只統計，不刪除）。
- **主控副本變動預覽**：主控副本相對最後封存新增、修改或缺少的路徑列在 `controller_changes`（最多 20 筆，總數見 `controller_change_count`）。尚未封存時比對原快照。副本仍會清理，請先保存需要的檔案。陌生檔案造成保留時請看 `reason` 的相對路徑。
- **任務保留與留存資料**：仍可繼續、狀態不明、等待決定、待復原或未確認容器移除時會列出保留原因。清理保留帳本、決定、討論摘要與雜湊及作者據以決定的報告。自測異常結束的受管暫存副本另於下次自測、收件或套用清理時回收。
- **接力的舊副本**：按整個任務判斷，列在 `relays`。只清理作者已採納並寫回、已拒絕或已放棄的任務，進行中、寫回中斷和待復原的任務完全不動。清掉的是工作副本、起點副本、測試紀錄和封存，帳本、作者看過的報告與修補檔都保留，放在該任務的 `reports` 資料夾。
  - 副本裡有沒寫回專案的內容時不會刪除，`reason` 是 `relay_unwritten`，檔案列在 `unwritten`。確定不要了才執行回覆的 `discard_command`。它綁定列出的那些內容，之後又有變動就要重看一次。
  - 帳本裡沒有紀錄、改名成 `kept-<代號>-<編號>` 保留的資料夾，不會自動清理。確認沒有需要的內容後自己刪除。
  - 已經交給下一棒的舊版本不算沒寫回的內容。副本裡有連結或不認得的資料夾時整個任務保留。
- 接力不支援檔名或資料夾名稱中含有這些字元 `[ ] ( ) @ + & ' % # ! $ , ; =`。
- **放棄接力**：作者明確說不做了時，由目前負責的 AI 執行下面這行，`--reason` 填作者的原話。設定是 `manual_cli` 時，由作者在自己的終端機執行並輸入確認碼。

  ```text
  python -B -m mah relay abandon --task-id <代號> --lease <租約> --decision-ref final:<代號> --reason "<作者的回覆>"
  ```

  - 任務狀態變成「作者已放棄」，`relay list` 要加 `--all` 才看得到。專案不會改變，副本留在原地，之後由 `mah cleanup` 照上面的規則處理。
  - 結束後不能恢復，也不能再測試、驗收、接手或採納先前的報告。要繼續請另開新的接力。
  - 已採納但寫回還沒完成時不能放棄，先執行 `relay recover`。已寫回或已拒絕的任務維持原狀。
- **作者結束的寫回**：寫回後又被改過的檔案無法撤回，作者可以決定用專案現在的樣子結束（`settle`）。這種任務的寫回備份只有一份，不會自動刪除，`reason` 是 `writeback_settled`。
- **匯入原文清理**：須另用 `python -B -m mah import cleanup <review_id> --apply`。除原有保護條件外，所有引用任務都須結束，且距最後相關事件嚴格超過 30 天。仍待核准的卡片只保護原文到建卡後第 30 天（含）。原文清理後仍可查來源與雜湊，若要核准請重新匯入並出卡。
- **一般 Run 清理條件**：只刪除已結束、而且已採納或拒絕（`accept`／`reject-result`）的 Run；`FAILED`、`FAILED_PRE_SUBMIT`、`CANCELLED`、`ABANDONED` 不需要採納決定。未結束的 Run、成功但尚未採納或拒絕的 Run、未到期的 Run 一律保留，清單會寫出原因。
- **Disposable Worktree 安全清理**：
  - 只在路徑是 `worktrees\<run_id>`、而且 HEAD 仍是快照提交或派工時的提交時，才會移除；不符合時 Worktree 和 Run 目錄都保留（`worktree_present`）。
  - Worktree 內任何層級（包含被 Git 忽略的檔案）有符號連結、junction 或其他 reparse point 時保留（`worktree_contains_link`）；`git status` 顯示任何修改或未追蹤檔案時也保留（`worktree_dirty`）。這兩項檢查在列出時和實際刪除前各做一次。
  - 清理不使用 `git worktree remove`（Windows 上它會穿過 Worktree 內的 junction，刪掉外部目錄的檔案），而是以不跟隨連結的方式自己刪除目錄，再由下方的 `git worktree prune` 移除登記。
  - 沒有 Run 紀錄的孤兒 Worktree 也會列出，只有快照提交訊息相符的才會移除；仍被待核准卡片或有效 Grant 引用的保留（`awaiting_dispatch`）。
  - Run 目錄或其中任何項目是符號連結或 junction 時拒絕刪除。帳本紀錄保留，刪除後 `python -B -m mah status <run_id>` 仍可查詢（`task_evidence` 會是 `missing`）。
- **`git worktree prune` 與刪除失敗處理**：只在 `--apply`、而且該 repo 所有可 prune 的登記都位於 `worktrees` 底下時才執行，否則只回報；只列出時，`prune` 清單以 `status: 將執行` 標示 `--apply` 會執行的 prune，但不實際執行。Run 目錄因檔案被鎖住等原因刪除失敗時，該 Run 保留並標示 `delete_failed`（附錯誤訊息），其餘項目照常處理並輸出報告。快照提交不另外清理，由 Git 自己的 gc 回收。

---

## 隔離自測環境與移除

- **定位與前置**：選用功能，只有 `mah team` 在 Worker 設定列出 `dev_tests` 時才會用到。**不用自測就不需要 Docker，拿掉 `dev_tests` 即可。** 需要已安裝並啟動的 Docker Desktop（Linux 容器）。環境不能用時不會改成在主機上跑測試。
- **三種狀態區分**：`python -B -m mah isolation setup`、`python -B -m mah isolation check` 以及含 `dev_tests` 的 `team prepare` 都會先區分「尚未安裝 Docker（`backend_missing`）」、「Docker Desktop 尚未啟動（`backend_unavailable`）」與「還沒有準備映像檔（`not_prepared`）」，各給對應下一步，並註明可拿掉 `dev_tests`。
- **準備與核對**：
  - `python -B -m mah isolation setup` 唯讀查詢官方映像檔；加上 `--confirm-download` 才會下載官方 Python 映像檔（約 43 MB）並建立一份沒有多餘設定的本機映像檔，重複執行不會重複下載。
  - `python -B -m mah isolation check` 建立一個空容器，核對斷網、唯讀、權限與資源上限（1 CPU、256 MB 記憶體、32 MB 暫存空間、64 程序、90 秒）後移除，並說明能不能用、該怎麼辦。
- **移除本機映像檔**：每個狀態資料夾另占約 172 MB（與官方映像檔合計約 360 MB）。`python -B -m mah isolation remove` 只列出紀錄，加上 `--confirm-remove` 才移除識別碼和唯一標籤都相符的本機映像檔。使用中會停下，官方映像檔保留。若中斷，請用同一設定重跑確認指令。需要時再執行 `python -B -m mah isolation setup --confirm-download`。若待清映像檔只有標籤或識別碼與現用紀錄相符，`isolation check` 會保留映像檔、提示原因並存入 `retained-*.json`，可繼續使用。

---

## 團隊卡與驗收專用檔案

- **團隊卡範圍**：共同唯讀列一次。每位 Worker 的「另可讀不可改」加上共同唯讀，就是該位的完整唯讀範圍。「負責修改」列出可讀寫的檔案。
- **資料夾範圍（`--shared-dir`、`--acceptance-only-dir`）**：出卡時展開成 Git 已追蹤的檔案，之後和逐一列出的檔案完全相同，受同樣的檢查與上限。略過的檔案列在 `left_out`，已從工作區刪除的檔案不列。同一任務重跑出卡時，若資料夾多了檔案，會因提案內容不同而拒絕，原卡不變。
- **驗收專用檔案（`--acceptance-only-file`）**：團隊出卡可重複加 `--acceptance-only-file tests/test_final.py`。既有檔案隨卡片凍結，主控、整合預跑與獨立驗收看得到，兩位 Worker 和隔離自測看不到。不可兼作共用、自測或修改檔案。
  - 指示、主控發言或匯入資料若含只有驗收檔才有的文字，mah 會擋下並指出是哪一段。可見檔案、核准的任務原文和已收件的成果不算。
  - 任務原文若含驗收檔的檔名或整行內容，出卡就會拒絕。只含引號內的文字時列在 `warnings`，請作者核准前確認那是規格用詞。
  - 可見檔案與驗收專用檔連續三行相同時，`warnings` 列出每對檔案首次相符的行號，略過空行與純括號行。整份相同或直接提及驗收檔名仍會拒絕。Worker 留言湊巧相同不會被擋。指定後下一輪只帶自測代號與狀態。

---

## 分行遮蔽與摘要上限

- **敏感欄位分行遮蔽**：自測輸出、失敗時保留的輸出與 Worker 自述會遮蔽敏感欄位的分行值。遇到括號或引號閉合、縮排退回或空行時結束，最多延續 64 行。舊報告按原版重建。
- **巢狀過深與匯入引用遮蔽**：含匯入的回傳若巢狀過深，診斷副本以「…（已截短）」標示，仍記錄失敗原因、證據與已回報的用量。錯誤訊息中的完整匯入引用會先換成引用標記，再截短。
- **自測失敗摘要上限**：自測確定失敗後才整理摘要，只取遮蔽後合計最多 64 KiB 的短行，原始行超過 1 KiB 就略過。整理失敗仍保留輸出結尾與原判定。

---

## 收件、整合與任務忙碌等待

- **收件與自測起始輪次**：單人與團隊的 Worker 自述都會先遮蔽並限制長度，再顯示及寫入新的 `result.json`，不改交付檔案。每項 `dev_tests` 可加 `"start_round": 2`，從這位 Worker 的第 2 輪起執行。先前輪次標記 `deferred`，不算失敗、不影響建議。團隊收件後，自測全過就先檢閱程式，仍可手動再派。未全過先查 `team status` 的結果與 `message`，由主控決定是否再派或整合。
- **任務忙碌等待**：團隊指令遇到同一任務正在做短暫檢查時，最多等 30 秒。等不到就說明是哪個操作還沒結束，這次不做任何改變，可以直接重送同一個指令。`status` 不必等。
- **共同開發結案**：`joint status` 顯示最後狀態。請用 `python -B -m mah audit <整合 Run>` 查看決定與證據。

---

## 報告、稽核與實作模型對照

- **時間與增刪行數**：新報告以出報告電腦的本地時間顯示，收據保存各時點的 UTC 時差。重看仍用原時差。團隊報告按分工列出整合後各檔案的增刪行數。逐輪列出的風險和未解問題是 Worker 自述，已遮蔽並限制長度，不算驗收。
- **用時與費用**：團隊每輪用時到交付檢查完成。收件與狀態的自測 `duration_seconds` 從記錄容器到確認移除，移除未確認時算到結果入帳，未建立時省略。收件提醒只列每人最新一輪。整合前的 `message` 提醒核對各輪自述。沒有正式異議時，討論摘要列出風險與未解問題總數。新報告費用最多六位小數。
- **匯入原文提醒**：Worker 負責的檔案若含匯入原文，新報告會在該段列出檔名和引用代號，不列原文。這是提醒，不影響能不能採納。
- **寫回不改變存取權限**：修改過的檔案沿用原本的權限，新增的檔案和資料夾和作者自己在那裡新增的一樣，Windows 和 Linux 都是。做不到時（例如 Linux 上檔案屬於另一個帳號）會在寫入前停下並說明。SELinux 標籤不處理。
- **稽核與寫回來源**：共同開發與團隊的 Worker 稽核列出整合 Run 的驗收與作者決定。寫回後 `audit` 的來源為 `applied` 表示核對範圍與本次成果一致，`changed` 表示另有變動或無法核對。
- **實作模型對照（`modelUsage`）**：收件、`status`、`audit` 和新報告並列要求名稱與 Claude CLI 最終結果的 `modelUsage`。沒有回報就標明，多個則全列。要求別名（如 `sonnet`）而回報同一系列的完整名稱時，只並列兩個名稱。系列不同、回報多個，或完整名稱不符時會提醒主控和作者，不影響驗收。別名與系列以內建模型目錄為準，目錄認不出就照常提醒。舊報告維持原文。

---

## 路徑、沙盒與進階設定

- **預設設定與子目錄**：`%LOCALAPPDATA%\zMAHarness\harness.local.toml`，預設子目錄為 `state`、`worktrees`、`gui`。[`harness.local.example.toml`](../harness.local.example.toml) 預設啟用 `["codex-exec", "gui-terra", "agy-print", "claude-print"]` 與對話核准（`codex_prompt`）。舊安裝的本機 TOML 會保留原本的 `adapters.enabled`，不會自動加入新 Worker；需啟用時再手動編輯。
- **Codex 沙盒重新導向**：Codex 在 Windows 的 workspace-write 沙盒會把 `%LOCALAPPDATA%` 重新導向到 `...\Packages\<套件名稱>\AC\...`，但 `%USERPROFILE%` 不變。zMAHarness 會自動辨識這種重新導向，改從 `%USERPROFILE%\AppData\Local` 讀取設定與帳本，`doctor.ps1` 也會顯示目前使用的路徑來源。沙盒只允許寫入工作資料夾，因此派工必須在沙盒外執行；出卡前的 `mah preflight` 偵測到沙盒時，卡片授權限制會註明「派工時需核准一次沙盒外執行」。若仍在沙盒內派工，`mah dispatch` 會在建立 Run、消耗 Grant 之前以結束碼 14 停止。
- **自訂 `ZMAHARNESS_HOME`**：可設定環境變數 `ZMAHARNESS_HOME` 指定 zMAHarness 的資料夾（取代 `%LOCALAPPDATA%\zMAHarness`），必須是絕對路徑。設定後 `setup.ps1`、`doctor.ps1` 與 `mah` 都只使用該位置，不會退回舊的 `MultiAgentHarness` 路徑。`state` 和 `worktrees` 預設建在它底下，因此不能位於任何 Git 工作區內（包括 zMAHarness clone 本身），也不能位於雲端同步資料夾內（例如 OneDrive），否則 CLI 會拒絕載入設定。
- **選填的輕量主控設定**：

```toml
[controller]
light_models = []
suggested_controller = "Codex Sol High"
```

`light_models` 是模型 ID 字串清單，預設空清單。主控確認目前模型 ID 與其中一項完全相符時，才會在 T1、T2 或 T5 的卡片提供輕量主控選項。`suggested_controller` 是建議切換到的主控名稱，預設為 `Codex Sol High`，切換由作者在主控介面完成。

- **專案 AI 設定檔排除（Disposable Worktree）**：`.claude/`、`CLAUDE.md`、`CLAUDE.local.md`、`.mcp.json`、`AGENTS.md`、`AGENTS.override.md`、`.agents/`、`.agent/`、`.gemini/`、`GEMINI.md`（任何層級）不會放進快照，Worker 看不到。

---

## 路線圖與既有安裝相容

- **已完成（3d）**：模型目錄（`mah/model_catalog.toml`）、本機覆寫（`models.local.toml`）、帳號可用模型偵測（`python -B -m mah models`）與額度感知路由（`python -B -m mah route`）。
- **T4 委派實作提議**預設開啟。既有額度快照顯示 GPT／Codex 主控已用至少 70%，且有不同額度池的合格 Worker 時，主控可依 `mah route` 的 `t4.eligible` 提議一次具名修改，仍須作者核准該卡才會派工。要關閉提議，請在本機 TOML 的 `[triggers]` 設定 `t4_delegate_enabled = false`。
- **既有安裝（舊版 `MultiAgentHarness` 路徑）**：新設定尚未建立時，`mah` 會退回舊的 `%LOCALAPPDATA%\MultiAgentHarness\harness.local.toml`（若存在）。執行新版初始化後會優先使用新設定。舊 Ledger 與 Run 保留在原處，查詢或收尾舊 Run 時在子命令前指定 `--config <舊設定檔>`。
- **舊版 Skill 名稱（`harness`）遷移**：重跑 `setup.ps1` 時，若 `.agents/skills` 或 `.claude/skills` 裡的舊 `harness` 目錄確認是本專案的舊安裝，會自動移除；同名但不屬於本專案的 Skill 一律保留，只顯示警告。
- **V1 檔案交接（舊版相容）**：V1 的規則與盤點見 [角色規範](ROLES.md) 和 [V1 盤點](v2/V1_INVENTORY.md)。不使用 V1 時，`doctor.ps1` 會顯示「未使用」，不影響結束碼。
