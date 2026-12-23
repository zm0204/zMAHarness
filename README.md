English | [README.en.md](README.en.md)

# zMAHarness

zMAHarness 是一套 Skill 加上 CLI 工具，讓你的 AI Agent（Codex、Claude Code 或 Antigravity）在你同意後找其他模型協助審查、提供第二意見或研究，並由主控自己驗收結果。

zMAHarness 採用 **Single-Agent First** 工作流。主控 Agent（日常預設 Codex Sol High）平常自行完成任務。遇到獨立審查有幫助的關鍵變更時，主控會提出協作建議，等你在對話中同意後才派工。主控會獨立核對 Worker 的結果，決定採納哪些建議，並繼續完成原任務。

## 適用環境

- **作業系統**　Windows 11。
- **主控**　[Codex Desktop](https://openai.com/codex/)、[Claude Code](https://code.claude.com/docs/) 或 [Antigravity](https://antigravity.google/)。
- **Gemini Worker（預設）**　從 [Google 官方文件](https://antigravity.google/docs/install?tab=cli) 安裝 Antigravity CLI（`agy`），並使用個人 Google AI Pro 訂閱登入。可用的模型分級與帳號實際可用清單以 `python -B -m mah models` 為準。`gemini-pro-orchestrator-` 開頭的 Orchestrator 模型會自行派出子代理，`--settings` 的 deny 規則能否約束子代理尚未驗證，zMAHarness 一律拒絕（出卡與派工皆為結束碼 2）。
- **Claude Worker（選用）**　以 `npm install -g @anthropic-ai/claude-code` 安裝 Claude Code CLI，再執行 `claude auth login`（或執行 `claude` 依畫面）以 Claude 帳號登入。zMAHarness 啟動 Worker 時不傳入任何 API 金鑰變數（移除所有 `ANTHROPIC_` 開頭的變數），出卡前也會以 `claude auth status` 確認 CLI 是以 Claude 訂閱帳號登入；未登入、登入已到期，或使用 API 金鑰、`apiKeyHelper`、第三方供應商時都不出卡。在這兩項檢查下，Worker 會使用你的 Claude 訂閱，跟你平常使用 Claude 共用同一份用量上限；實際計費仍以 Anthropic 的帳號設定為準。你自己在終端機執行 `claude` 時不受這些檢查保護。殘餘風險：使用者層級的 `~/.claude/CLAUDE.md` 與 `~/.claude/settings.json` 裡的 hooks 等使用者設定仍會載入 Worker，無法以參數關閉；請保持這些設定不含會寫檔、連網或改變指示的內容。zMAHarness 只啟動套件內的原生 `claude.exe`，不經由 npm 的 `claude.cmd` 轉呼。
- **GPT Worker（選用）**　以 `npm install -g @openai/codex` 安裝 Codex CLI，再執行 `codex login` 以 ChatGPT 帳號登入。zMAHarness 啟動 Worker 時不傳入任何 API 金鑰變數（移除所有 `OPENAI_` 開頭的變數，以及 `CODEX_HOME` 以外的 `CODEX_` 變數），出卡前也會以 `codex login status` 確認 CLI 是以 ChatGPT 帳號登入；未登入或以 API 金鑰登入時都不出卡。在這兩項檢查下，Worker 會使用你的 ChatGPT 訂閱，跟你平常使用 Codex 共用同一份用量上限（`codex-exec` 與 Codex Desktop 共用同一份 ChatGPT 額度，Desktop 用完時 Worker 也會失敗）；實際計費仍以 OpenAI 的帳號設定為準。執行期間只要 JSONL 出現工具項目，該次結果一律判為不可驗收。`codex-exec` **只支援 Context-Bundle**。GPT code-mode 模型可能看見 `functions.exec`、`functions.wait`，兩者的執行端必須停用。每次派工前都會自動探測工具宣告，新版 CLI 註冊的未知工具會被拒絕。帳號實際可用的 GPT 模型與思考程度以 `python -B -m mah models` 為準（探測細節見 [Adapter 說明](docs/ADAPTERS.md#codex-exec)）。若 Codex 日後提供正式零工具入口，將改用該入口。Codex 仍可能載入全域 `AGENTS.md` 或在正式執行時刷新模型目錄，詳見 [Adapter 說明](docs/ADAPTERS.md#codex-exec)。最後實測版本是 codex-cli 0.169.0（見 [smoke 紀錄](docs/v2/CODEX_SMOKE_TEST.md)）；不鎖定版本，升級後由派工前的功能與工具宣告檢查把關，不合格就拒絕派工。zMAHarness 只啟動套件內的原生 `codex.exe`，不經由 npm 的 `codex.cmd` 轉呼。
- **本機工具**　Git、PowerShell 5.1 或 7、Python 3.11 以上。請將要使用的 `python.exe` 加入 PATH，並啟用 Python 使用者套件目錄。

可在一般 PowerShell 終端機執行 `winget install -e --id Python.Python.3.13`，或從 python.org 安裝並勾選 **Add python.exe to PATH**。如果 `python.exe` 指向 `Microsoft\WindowsApps` 且無法執行，那是 Microsoft Store 的假捷徑，不是真的 Python；請到「設定 → 應用程式 → 進階應用程式設定 → 應用程式執行別名」關閉 `python.exe` 和 `python3.exe`，重開終端機後再執行安裝。

## Worker 驗收狀態

| Worker | 驗收範圍 |
| --- | --- |
| Gemini | **歷史驗收紀錄**：T5 觸發 作者的實際 Python 專案（表格比對工具）跨專案 Second Opinion，以 Context-Bundle 模式經 `agy-print` 請求 `gemini-3.8-flash-high · high`。主控獨立查核後採納建議，帳本記錄為 `SUCCEEDED`／`ACCEPTED`。**離線測試**：以 Flash Low Review 的去識別化真實收據驗證重收集與 Verifier。當時其他模型與思考程度、Research 模板的真實端到端流程尚未驗收；當時 Disposable Worktree 已由 Claude（`agy-print`）驗收，現已停用於該 Adapter。Flash 已從 agy 帳號下架，由 Hydrogen 接替。Hydrogen low 已真實派工驗收（2026-12-03，`agy` 1.5.16）。 |
| Claude（`agy-print`） | **真實派工已驗收**：`claude-sonnet-5-5-medium`，Disposable Worktree，Review，`SUCCEEDED`／`ACCEPTED`（2026-11-18），審查對象是 zMAHarness 本身。**Disposable Worktree 已停用（2026-12-03 安全實測）**。agy 搭配 Claude 時會在 JSON 前面加上說明文字，自 `28d8a9a` 起允許這種輸出。 |
| Claude（`claude-print`） | **真實派工已驗收**：作者的實際 Python 專案（表格比對工具），`sonnet · medium` 與 `opus · medium`。兩筆皆為 Context-Bundle Review，`SUCCEEDED`／`ACCEPTED`。Opus 於 2026-11-15 驗收，Worker 回報的模型為 `claude-opus-5-5`。<br>Windows 上的 T4、T5 委派實作各完成一次實機驗收與採納。主控為 Codex，Worker 為 Claude Code CLI `2.1.336`（`sonnet`、effort `low`）。T4 依 ChatGPT `app_server` 快取快照判斷資格，主控提議後由使用者採納。實驗時在本機調低了 `t4_codex_used_percent`，正式預設的 70% 尚未在實機觸發。被拒的卡與同家族卡均未建立 Grant，也未啟動 Worker。單次 Grant 用完後，即使換新 Run ID 仍被拒絕。採納前已在獨立目錄驗收，T4 不成立時 T5 仍可完成。來源未變時重跑 `collect` 與 `verify`，結果不變。全檔使用 CRLF 時保留 CRLF，混用換行時可能整檔轉成 LF，這些差異會計入變更行數，超過上限就會被閘門拒絕。建議出卡前先統一換行。<br>實機驗收過的負例涵蓋工作區外路徑（含 UNC、裝置路徑、8.3 短名、junction／symlink）的讀寫、存取來源 repo 的 `.git`、替代資料流（ADS）、提示注入、父程序 API 金鑰不外流、中斷、高風險 finding 被安全閘門擋下，以及主控拒絕交付。Windows 的逾時只有自動化測試覆蓋。Linux 已在 WSL2 Ubuntu 26.04（ext4、Linux 原生 Claude Code `2.1.336`、`sonnet`、effort `low`）實機驗收：具名檔案編輯、工作區外的讀取與新建檔案被拒、單次核准、封存交付與獨立驗收、高風險 finding 被安全閘門擋下，以及中斷與逾時後程序樹清空。其他 Linux 發行版尚未驗證。 |
| GPT（`codex-exec`） | **真實派工已驗收**：作者的實際 Python 專案（表格比對工具），主控 Claude Code，`gpt-5.6-terra · medium`，Context-Bundle，`SUCCEEDED`／`ACCEPTED`；`gpt-6.2-sol · low` 與 `gpt-6.2-sol · medium`，Context-Bundle，`SUCCEEDED`／`ACCEPTED`（2026-11-19）。GPT 預設建議為 `gpt-6.2-sol`；`gpt-6.1-terra` 改為可指定，它唯一一次真實派工在 900 秒內沒有任何輸出而逾時。只支援 Context-Bundle。 |
| Terra GUI | 曾以隔離環境實測 V1 檔案交接，V2 正式 GUI 派工尚未驗收。 |
| API Worker（`openai-api`） | LM Studio 已真實驗收（2026-12-02）。雲端 provider 尚未支援。 [驗收紀錄](docs/v2/API_SMOKE_TEST.md) |

可用的模型目錄、帳號偵測結果與額度狀態以 `python -B -m mah models`（加 `--all` 列出未分級模型、`--refresh` 略過快取）為準。

## 名詞

| 名詞 | 意思 |
| --- | --- |
| 主控 | 你平常對話的 AI Agent（Codex Desktop、Claude Code 或 Antigravity）。它負責原任務、提出協作建議，並驗收 Worker 的結果。 |
| Worker | 被派工的另一個模型，經由本機 CLI（`agy`、`claude`、`codex`）執行，只做唯讀分析。 |
| Adapter | zMAHarness 啟動某一種 Worker CLI 的模組：`agy-print`（Gemini）、`claude-print`（Claude）、`codex-exec`（GPT）。 |
| 卡片 | 主控在對話中顯示的協作建議，列出模型、任務與範圍，等你同意。 |
| Grant | 你同意一張卡片後產生的授權紀錄，綁定範圍與派工次數。 |
| Run | 一次派工。每個 Run 有自己的 Run ID、收據與結果。 |
| 帳本（Ledger） | 本機 SQLite 資料庫，記錄卡片、Grant、Run 與驗收狀態。 |
| T1～T5 | 主控提出協作建議的五種觸發條件：T1 同一錯誤多次修正仍失敗；T2 變更觸及高風險路徑且差異行數多；T3 需要大量閱讀但產出很小；T4 主控額度使用率偏高；T5 你主動要求協作。門檻在本機 TOML 的 `[triggers]`。 |

## 三步快速開始

請在一般的 PowerShell 終端機執行 `setup.ps1`，不要透過 AI Agent 的受限沙盒執行；安裝需要寫入目前使用者的 Python 套件目錄與技能目錄。

```powershell
# 1. 下載並進入專案
git clone https://github.com/zm0204/zMAHarness.git
Set-Location zMAHarness

# 2. 安裝到目前 Windows 使用者
.\setup.ps1

# 3. 檢查環境
.\doctor.ps1
```

初始化會在 clone 目錄內建立 `.local/settings.json` 與工作目錄（V1 檔案交接流程使用，已存在時沿用，不會進入 Git），並建立本機設定 `%LOCALAPPDATA%\zMAHarness\harness.local.toml`。它會將引擎路徑以 ASCII 跳脫格式註冊到目前 Python 的使用者套件目錄 `zmaharness.pth`，可支援中文 clone 路徑。完整 Skill（含 `references/`）會同步安裝到以下三處。

- `%USERPROFILE%\.agents\skills\zmaharness\`
- `%USERPROFILE%\.claude\skills\zmaharness\`
- `%USERPROFILE%\.gemini\config\skills\zmaharness\`

重跑會保留現有 TOML 和 V1 本機設定，並更新引擎註冊及三處 Skill。安裝只需要一般使用者權限，Python 端只用標準函式庫。Doctor 可離線檢查 CLI 匯入、`agy.exe` 的安裝線索、本機 TOML 與 Codex、Claude Code 兩處 Skill 的一致性。實際登入、模型可用性及主控介面的 Skill 載入需在使用時確認。

Doctor 的每一行以 `[通過]`、`[警告]`、`[需人工驗證]` 或 `[失敗]` 開頭。只有 `[失敗]` 會讓結束碼變成 1；`[需人工驗證]` 是 Doctor 無法離線確認的項目（例如登入狀態），不代表安裝有問題。沒有安裝的選用 Worker 會顯示為 `[需人工驗證]`，不使用該 Worker 時可以忽略。輸出最後的「V1 檔案交接（舊版相容）」段落只與舊的 GUI 檔案交接流程有關。

舊安裝的本機 TOML 會保留原本的 `adapters.enabled`，不會自動加入新的 Worker。要使用 Claude Worker，請手動把 `"claude-print"` 加進 `adapters.enabled`；Doctor 找到 claude 執行檔但尚未啟用時會提示寫法。

Skill 舊名為 `harness`。重跑安裝時，若 `.agents/skills` 或 `.claude/skills` 裡的舊 `harness` 目錄確認是本專案的舊安裝，會自動移除。同名但不屬於本專案的 Skill 一律保留，只顯示警告。

## 在任意專案協作

安裝後，用選定的主控開啟要工作的 Git 專案。Codex Desktop 用 `$zmaharness` 呼叫，Claude Code 用 `/zmaharness`。也可以直接交辦開發工作，符合協作條件時，主控會在對話中顯示 **【zMAHarness 協作建議】**，列出觸發原因、建議模型、任務與範圍、授權限制及協作理由。卡片和回覆使用你提問的語言，品牌、模型 ID 與指令名保留原文。

出卡前，主控會執行一次唯讀的 `mah route`，一次完成既有 `mah preflight` 檢查（本機 Git 專案、本機設定、Worker 啟用與執行檔、Claude／GPT 訂閱登入）、帳號可用模型偵測與額度查詢，並依異質優先原則選出卡片的選項 2（建議）與選項 3（備選）；使用者手打指定模型或別名時則以 `mah route --override` 解析。檢查不通過或所有可用 Worker 都在冷卻／額度用完時不出卡，主控會說明原因並自己繼續原任務。`mah preflight` 的 `checks` 逐項列出結果。模型代號通過只表示格式與轉接器規則允許。未檢查或無法確認的額度不代表可用。若訊息是「不是 Git 專案」或「無法檢查 Git 專案」，也可能是因為目標不在主控目前的工作資料夾內，或被沙盒限制存取；請在該專案開啟主控後再試。

- **不同意**　主控立即自行繼續原任務，同一問題不會反覆詢問。
- **繼續協作**　可選擇建議模型、備選模型，或手打調整模型、思考程度及縮小檔案範圍。主控依你的選擇準備資料與 Grant，派工後獨立驗收並決定是否採納。對話核准（`codex_prompt`）每張卡固定 1 次；終端機核准（`manual_cli`）的 Disposable Worktree 卡片最多可到 `limits.max_dispatches_per_grant`，Context-Bundle 卡片在兩種模式都是 1 次。

`python -B -m mah --help` 可在其他專案目錄執行。`--repo` 和派工卡的 `repo_root` 都應指向**目前工作的目標 Git 根目錄**。zMAHarness clone 目錄是 Python 引擎的位置。

| 審查模式 | 適用情況 |
| --- | --- |
| **Context-Bundle** | 1～2 個核心檔案能完整封裝在預設 32 KB 的任務上限內。可以審查未提交的完整檔案。 |
| **Disposable Worktree** | 跨檔、大檔或需要追查關聯檔案。快照納入未提交變更與符合規則的新檔，必要時只在分離 HEAD 上建立本機匿名提交。專案的 AI 設定檔（`.claude/`、`CLAUDE.md`、`CLAUDE.local.md`、`.mcp.json`、`AGENTS.md`、`AGENTS.override.md`、`.agents/`、`.agent/`、`.gemini/`、`GEMINI.md`，任何層級）不會放進快照，Worker 看不到。 |

兩種模式都會綁定核准範圍並保存收據。驗收成功後仍由主控決定是否採納。遇到送出狀態不明，先查現有收據與結果。Worker 與主控使用同一 Windows 帳號，唯讀限制依賴 CLI 的會話設定，工具行為未獲 OS 層完整驗證。詳見 [協作規範](.agents/skills/zmaharness/SKILL.md) 和 [使用風險](DISCLAIMER.md)。

### 同意的信任模型

核准後用 `grant_id` 接續。卡片全文見 `mah card show <card_id>`，授權範圍與核准證據見 `mah grant show <grant_id>`。

- **對話核准（`codex_prompt`，預設）**：你在主控對話中同意後，由主控執行 `mah grant approve --via codex_prompt` 寫入同意紀錄。這筆紀錄是主控寫入的，CLI 只能檢查卡片雜湊、範圍與次數，無法防止不遵守 Skill 的主控自行寫入。
- **終端機核准（`manual_cli`）**：需要硬性保證時，在本機 TOML 設定 `approval.mode = "manual_cli"`。之後每張卡都必須由你在互動終端機執行 `mah grant approve <card_id> --sha <完整 SHA-256> --via manual_cli`，親手輸入畫面上的確認碼；`--via codex_prompt` 會以結束碼 10 拒絕。預設的 `codex_prompt` 模式兩種方式都接受。

### 委派實作

單獨委派只支援 `claude-print`。[共同開發](.agents/skills/zmaharness/references/joint.md)和[團隊](.agents/skills/zmaharness/references/team.md)另可選 `codex-exec`，由模型提出修改、mah 套用，尚未用真實模型驗收。當 `mah route` 回傳 `t4.eligible: true`（T4），或使用者明確要求委派具名修改（T5）時，主控可用 `mah delegate prepare` 出卡。每次派工都需要使用者同意。
`mah route --task delegate_implement --mode worktree` 以唯讀方式檢查無 Git 的 `directory-v1` 快照路線，預設建議 `claude-print / sonnet / low`，以既有額度快照排序。主控為 Claude 時會拒絕同家族推薦，委派實作也不接受 `--mode bundle`。

Worker 只有 `Read` 與 `Edit` 工具，不能執行指令，只能在可拋棄的工作區修改。交付須通過安全閘門與主控驗收，絕不自動合併。寫入派工允許同一 minor 版本（`2.1.x`）內的更新，minor 或 major 版本一旦變更即拒絕。

## 本機設定與故障排除

- **模型目錄、本機分級與額度感知**：
  - **模型目錄**：由維護者管理的 [`mah/model_catalog.toml`](mah/model_catalog.toml) 定義模型分級、別名與任務路由；`git pull` 即生效，不必重新同步 Skill。表裡沒有的模型一律視為「未分級」，可手動指定但不會自動推薦。目錄只影響推薦，不影響既有卡片、Grant 與派工授權。執行 `python -B -m mah models` 可查看目錄、帳號實際偵測結果與額度狀態（`--all` 顯示完整未分級清單、`--refresh` 重新查詢）。
  - **本機覆寫（`models.local.toml`）**：需要自訂分級或路由參數時，複製範本 [`models.local.example.toml`](models.local.example.toml) 到 `%LOCALAPPDATA%\zMAHarness\models.local.toml`（與 `harness.local.toml` 同目錄）。本機檔有語法或欄位錯誤時會整份忽略並退回內建目錄，不擋派工；內建目錄中的 `refused` 模型不可被本機取代。
  - **額度感知與快取**：僅在出卡（`mah route`）與 `mah models` 查詢，且一律採 fail-open（查不到視為 `unknown`，不擋派工）。**GPT** 經 `codex app-server` 的 `account/rateLimits/read` 主動查詢（不推論、絕不使用額度重設券）；**Claude** 由 `mah` 內部以 `Popen` 呼叫 `claude -p "/usage" --output-format json --no-session-persistence` 主動查詢（主控不得自己在 shell 執行 `/usage`），附帶防計費檢查與 CLI 斷路器；**agy** 從帳本與失敗 Run 的 `agy.stderr.txt` 429 收據唯讀推導冷卻，不改帳本 schema。偵測與額度快取存在 `state\routing_cache.json`；每次沙盒外 `mah dispatch` 完成後會以 best-effort 刷新快取，讓沙盒內的出卡在查不到時仍可沿用 24 小時內尚未重設的 `tight`／`exhausted` 訊號。
- **設定位置**：`%LOCALAPPDATA%\zMAHarness\harness.local.toml`，預設子目錄為 `state`、`worktrees`、`gui`。`agy-print` 和對話核准（`codex_prompt`）預設啟用。CLI 會話固定停用 AI Credits。
- **派工稽核**。`mah audit <run_id> [--json]` 以唯讀方式查看派工時間軸、各步驟的執行者及證據完整性。預設輸出中文時間軸，加入 `--json` 可取得結構化資料。完整性異常只在輸出中標示，帳本與狀態保持原樣。詳見[派工稽核操作說明](docs/ADAPTERS.md#派工稽核)。
- **舊資料清理**　執行 `mah cleanup` 預覽過期的 Run、Disposable Worktree 與共同開發任務。共同開發按整個任務判斷，結束且最後相關事件嚴格超過 `privacy.retain_run_dirs_days`（預設 30 天，可用 `--older-than-days N` 覆寫）才清理。仍可繼續、狀態不明、等待決定、待復原或未確認容器移除時會列出保留原因。清理保留帳本、決定、討論摘要與雜湊及作者據以決定的報告。中斷可重跑 `mah cleanup --apply`。自測異常結束的受管暫存副本另於下次自測、收件或套用清理時回收。
  - 主控副本相對最後封存新增、修改或缺少的路徑列在 `controller_changes`（最多 20 筆，總數見 `controller_change_count`）。尚未封存時比對原快照。副本仍會清理，請先保存需要的檔案。陌生檔案造成保留時請看 `reason` 的相對路徑。
  - 預設只列出（JSON），不寫入任何東西。確認清單後加 `--apply` 才會刪除，刪除無法復原。設定值 `0` 代表停用，只能列出，`--apply` 以結束碼 2 拒絕。`doctor.ps1` 會顯示目前可清理的 Run、Worktree 數量與大約佔用空間（只統計，不刪除）。
  - 匯入原文須另用 `mah import cleanup <review_id> --apply`。除原有保護條件外，所有引用任務都須結束，且距最後相關事件嚴格超過 30 天。仍待核准的卡片只保護原文到建卡後第 30 天（含）。原文清理後仍可查來源與雜湊，若要核准請重新匯入並出卡。
  - 只刪除已結束、而且已採納或拒絕（`accept`／`reject-result`）的 Run；`FAILED`、`FAILED_PRE_SUBMIT`、`CANCELLED`、`ABANDONED` 不需要採納決定。未結束的 Run、成功但尚未採納或拒絕的 Run、未到期的 Run 一律保留，清單會寫出原因。
  - Disposable Worktree 只在路徑是 `worktrees\<run_id>`、而且 HEAD 仍是快照提交或派工時的提交時，才會移除；不符合時 Worktree 和 Run 目錄都保留（`worktree_present`）。Worktree 內任何層級（包含被 Git 忽略的檔案）有符號連結、junction 或其他 reparse point 時保留（`worktree_contains_link`）；`git status` 顯示任何修改或未追蹤檔案時也保留（`worktree_dirty`）。這兩項檢查在列出時和實際刪除前各做一次。清理不使用 `git worktree remove`（Windows 上它會穿過 Worktree 內的 junction，刪掉外部目錄的檔案），而是以不跟隨連結的方式自己刪除目錄，再由下方的 `git worktree prune` 移除登記。沒有 Run 紀錄的孤兒 Worktree 也會列出，只有快照提交訊息相符的才會移除；仍被待核准卡片或有效 Grant 引用的保留（`awaiting_dispatch`）。
  - Run 目錄或其中任何項目是符號連結或 junction 時拒絕刪除。帳本紀錄保留，刪除後 `mah status <run_id>` 仍可查詢（`task_evidence` 會是 `missing`）。
  - `git worktree prune` 只在 `--apply`、而且該 repo 所有可 prune 的登記都位於 `worktrees` 底下時才執行，否則只回報；只列出時，`prune` 清單以 `status: 將執行` 標示 `--apply` 會執行的 prune，但不實際執行。Run 目錄因檔案被鎖住等原因刪除失敗時，該 Run 保留並標示 `delete_failed`（附錯誤訊息），其餘項目照常處理並輸出報告。快照提交不另外清理，由 Git 自己的 gc 回收。
- **Run 卡住時**：`mah cleanup` 不會碰未結束的 Run。若 Run 卡住（例如所有派工都以結束碼 13 被拒），執行 `mah resolve <run_id> --mark-failed --reason "<原因>"` 結束它，Run 會變成 `FAILED`，Grant 不退回；不要手動刪除未結束 Run 的收據檔，否則它無法正常收集。
- **codex-exec 一律以結束碼 17 拒絕，訊息提到 system Codex configuration 或 Windows Codex policy**：`C:\ProgramData\OpenAI\Codex\config.toml`、`requirements.toml` 或登錄檔 `HKLM\SOFTWARE\Policies\OpenAI\Codex` 的 `RequirementsPath` 存在時，Codex 會套用這些系統層設定，`--ignore-user-config` 擋不住，可能改變模型供應商、模型目錄或工具，所以 zMAHarness 一律拒絕。若這些檔案是你自己建立的，移除或改名後重試；若由公司管理，請不要繞過，改用其他 Worker。
- **隔離自測環境**：選用，需要正在執行的 Docker Desktop，使用 Linux 容器。`mah isolation setup` 唯讀查詢官方映像檔，查不到會顯示「無法確認」，加上 `--confirm-download` 才會下載官方 Python 映像檔（約 43 MB）並建立一份沒有多餘設定的本機映像檔，重複執行不會重複下載。`mah isolation check` 建立一個空容器，核對斷網、唯讀、權限與資源上限後移除，並說明能不能用、該怎麼辦。環境不能用時不會改成在主機上跑測試。目前只有 `mah team` 會用到，在 Worker 設定列出 `dev_tests` 才會執行。
- **移除自測環境**　每個狀態資料夾另占約 172 MB。`mah isolation remove` 只列出紀錄，加上 `--confirm-remove` 才移除識別碼和唯一標籤都相符的本機映像檔。使用中會停下，官方映像檔保留。若中斷，請用同一設定重跑確認指令。需要時再執行 `mah isolation setup --confirm-download`。若待清映像檔只有標籤或識別碼與現用紀錄相符，`isolation check` 會保留映像檔、提示原因並存入 `retained-*.json`，可繼續使用。
- **團隊卡**　共同唯讀列一次。每位 Worker 的「另可讀不可改」加上共同唯讀，就是該位的完整唯讀範圍。「負責修改」列出可讀寫的檔案。
- **驗收專用檔案**　團隊出卡可重複加 `--acceptance-only-file tests/test_final.py`。既有檔案隨卡片凍結，主控、整合預跑與獨立驗收看得到，兩位 Worker 和隔離自測看不到。不可兼作共用、自測或修改檔案。指示、主控發言或匯入資料若含只有驗收檔才有的文字，mah 會擋下並指出是哪一段。可見檔案、核准的任務原文和已收件的成果不算。任務原文若含驗收檔的檔名或整行內容，出卡就會拒絕。只含引號內的文字時列在 `warnings`，請作者核准前確認那是規格用詞。可見檔案與驗收專用檔連續三行相同時，`warnings` 列出每對檔案首次相符的行號，略過空行與純括號行。整份相同或直接提及驗收檔名仍會拒絕。Worker 留言湊巧相同不會被擋。指定後下一輪只帶自測代號與狀態。
- **分行遮蔽**　自測輸出、失敗時保留的輸出與 Worker 自述會遮蔽敏感欄位的分行值。遇到括號或引號閉合、縮排退回或空行時結束，最多延續 64 行。舊報告按原版重建。含匯入的回傳若巢狀過深，診斷副本以「…（已截短）」標示，仍記錄失敗原因、證據與已回報的用量。錯誤訊息中的完整匯入引用會先換成引用標記，再截短。自測確定失敗後才整理摘要，只取遮蔽後合計最多 64 KiB 的短行，原始行超過 1 KiB 就略過。整理失敗仍保留輸出結尾與原判定。
- **收件與整合**　單人與團隊的 Worker 自述都會先遮蔽並限制長度，再顯示及寫入新的 `result.json`，不改交付檔案。每項 `dev_tests` 可加 `"start_round": 2`，從這位 Worker 的第 2 輪起執行。先前輪次標記 `deferred`，不算失敗、不影響建議。團隊收件後，自測全過就先檢閱程式，仍可手動再派。未全過先查 `team status` 的結果與 `message`，由主控決定是否再派或整合。
- **任務忙碌時**　團隊指令遇到同一任務正在做短暫檢查時，最多等 30 秒。等不到就說明是哪個操作還沒結束，這次不做任何改變，可以直接重送同一個指令。`status` 不必等。
- **共同開發結案**　`joint status` 顯示最後狀態。請用 `mah audit <整合 Run>` 查看決定與證據。
- **報告與稽核**　新報告以出報告電腦的本地時間顯示，收據保存各時點的 UTC 時差。重看仍用原時差。團隊報告按分工列出整合後各檔案的增刪行數。逐輪列出的風險和未解問題是 Worker 自述，已遮蔽並限制長度，不算驗收。團隊每輪用時到交付檢查完成。收件與狀態的自測 `duration_seconds` 從記錄容器到確認移除，移除未確認時算到結果入帳，未建立時省略。收件提醒只列每人最新一輪。整合前的 message 提醒核對各輪自述。沒有正式異議時，討論摘要列出風險與未解問題總數。新報告費用最多六位小數。Worker 負責的檔案若含匯入原文，新報告會在該段列出檔名和引用代號，不列原文。這是提醒，不影響能不能採納。共同開發與團隊的 Worker 稽核列出整合 Run 的驗收與作者決定。寫回後 `audit` 的來源為 `applied` 表示核對範圍與本次成果一致，`changed` 表示另有變動或無法核對。
- **實作模型**　收件、`status`、`audit` 和新報告並列要求名稱與 Claude CLI 最終結果的 `modelUsage`。沒有回報就標明，多個則全列。要求別名（如 `sonnet`）而回報同一系列的完整名稱時，只並列兩個名稱。系列不同、回報多個，或完整名稱不符時會提醒主控和作者，不影響驗收。別名與系列以內建模型目錄為準，目錄認不出就照常提醒。舊報告維持原文。
- **移除 zMAHarness**：刪除 Python 使用者套件目錄中的 `zmaharness.pth`（位置可用 `python -m site --user-site` 查詢）、上述三處 `zmaharness` Skill 目錄，以及 `%LOCALAPPDATA%\zMAHarness`，最後刪除 clone 目錄。
- **Worker 執行檔**：zMAHarness 只從 PATH 中的絕對路徑尋找 `claude`、`codex`、`agy`，不使用目前目錄或相對路徑下的同名檔案；解析結果位於目標專案、工作樹或 Bundle 目錄內時一律拒絕（結束碼 14）。
- **既有安裝**：新設定尚未建立時，`mah` 會退回舊的 `%LOCALAPPDATA%\MultiAgentHarness\harness.local.toml`（若存在）。執行新版初始化後會優先使用新設定。舊 Ledger 與 Run 保留在原處，查詢或收尾舊 Run 時在子命令前指定 `--config <舊設定檔>`。
- **其他專案找不到 `mah`**：確認該終端與安裝時使用相同的 Python，並啟用 Python 使用者套件目錄。移動 clone 或更換 Python 後請重跑安裝。也可暫時將引擎根目錄加入 `PYTHONPATH`。
- **找不到 Skill**：重開主控應用程式或建立新對話，再於 Codex Desktop 輸入 `$zmaharness`，或於 Claude Code 輸入 `/zmaharness`。
- **找不到 `agy`**：Doctor 會找 PATH 或標準安裝位置 `%LOCALAPPDATA%\agy\bin\agy.exe`。自訂安裝可在本機 TOML 指定 `agy_command`。
- **PowerShell 無法執行腳本**：確認來源與所在機器的執行原則。若允許，可對單次程序執行 `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\setup.ps1`，並以同樣方式執行 Doctor。

### 在 Codex 沙盒中使用

Codex 在 Windows 的 workspace-write 沙盒會把 `%LOCALAPPDATA%` 重新導向到 `...\Packages\<套件名稱>\AC\...`，但 `%USERPROFILE%` 不變。zMAHarness 會自動辨識這種重新導向，改從 `%USERPROFILE%\AppData\Local` 讀取設定與帳本，Doctor 也會顯示目前使用的路徑來源。

沙盒只允許寫入工作資料夾，因此派工必須在沙盒外執行。出卡前的 `mah preflight` 偵測到沙盒時，卡片的授權限制會註明「派工時需核准一次沙盒外執行」，派工時 Codex 會請你核准一次。若仍在沙盒內派工，`mah dispatch` 會在建立 Run、消耗 Grant 之前以結束碼 14 停止。

也可以設定環境變數 `ZMAHARNESS_HOME` 指定 zMAHarness 的資料夾（取代 `%LOCALAPPDATA%\zMAHarness`），必須是絕對路徑。設定後 `setup.ps1`、Doctor 與 `mah` 都只使用該位置，不會退回舊的 `MultiAgentHarness` 路徑。`state` 和 `worktrees` 預設會建在它底下，所以它不能位於任何 Git 工作區內（包括 zMAHarness clone 本身），也不能位於雲端同步資料夾內（例如 OneDrive），否則 CLI 會拒絕載入設定。

### 選填的輕量主控設定

```toml
[controller]
light_models = []
suggested_controller = "Codex Sol High"
```

`light_models` 是模型 ID 字串清單，預設空清單。主控確認目前模型 ID 與其中一項完全相符時，才會在 T1、T2 或 T5 的卡片提供輕量主控選項。`suggested_controller` 是建議切換到的主控名稱，預設為 `Codex Sol High`，切換由你在主控介面完成。

## 路線圖

- **已完成（3d）**：模型目錄（`mah/model_catalog.toml`）、本機覆寫（`models.local.toml`）、帳號可用模型偵測（`mah models`）與額度感知路由（`mah route`）。

- **T4 委派實作提議**預設開啟。既有額度快照顯示 GPT／Codex 主控已用至少 70%，且有不同額度池的合格 Worker 時，主控可依 `mah route` 的 `t4.eligible` 提議一次具名修改。仍須你核准該卡才會派工。要關閉提議，請在本機 TOML 的 `[triggers]` 設定 `t4_delegate_enabled = false`。

## 離線驗證

在 zMAHarness clone 根目錄執行以下命令。測試使用合成資料及本機替身。

```powershell
python -B -m unittest discover -s tests/v1 -q
python -B -m unittest discover -s tests/v2 -q
```

若 Windows 未開啟開發人員模式，且一般使用者沒有建立符號連結的權限，相關測試會顯示為略過，屬於正常現象；有權限的環境仍會執行完整斷言。

V1 的檔案交接與中斷復原規則見 [角色規範](docs/ROLES.md) 和 [V1 盤點](docs/v2/V1_INVENTORY.md)。要新增 Worker Adapter，見 [docs/ADAPTERS.md](docs/ADAPTERS.md)。請讓本機設定、SQLite、任務紀錄及私人驗證報告留在本機。Git 白名單只納入專案程式、通用文件與已去識別化的測試資料。

## 開發方式

本專案由作者負責需求定義、架構設計與驗收標準，並以多個 AI 協作實作：

- **Codex（GPT）**：主要實作與測試。
- **Claude**：部分實作、規格設計與獨立驗收。
- **Gemini**：架構審查，並以 Worker 身分參與真實派工審查。

每個階段都經過獨立審查與測試驗收後才合併。本專案本身就是 zMAHarness「主控負責到底、協作需經同意、結果需獨立驗收」理念的實踐。

授權：MIT，見 [LICENSE](LICENSE)。同時請參閱 [DISCLAIMER.md](DISCLAIMER.md)。回報安全問題的方式見 [SECURITY.md](SECURITY.md)。
