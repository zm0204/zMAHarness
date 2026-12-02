# openai-api 真實 Smoke Test（4a-1 精簡版）

## 目的與範圍

依第 4 階段規格（`spec-api-worker.md` §9.2，S0～S10）在 `phase4a-1` 分支（基準 commit `3961358`）對 `openai-api` 執行一次免費的本機 LM Studio 真實派工驗收，確認 `preflight` → 對話出卡 → `bundle` → `card` → `grant` → `dispatch` → 獨立查核 → `verify` → `accept` → 重複 `collect` → 伺服器關閉後 `preflight` 阻擋的完整鏈路。

4a-1 尚未實作 `mah route` 與 `mah models` 的 `openai-api` 整合，本次不經 `mah route`，由主控依 `mah preflight` 結果手寫卡片，仍完整遵守先出卡、暫停、收到使用者同意回覆後才建卡核准派工的規則。

## 環境與設定

- 作業系統與執行環境：Windows 11、PowerShell 5.1、Python 3.13（只使用標準函式庫）。
- 主控環境：Antigravity（沙盒會以 `WinError 10013` 阻擋 loopback 連線，所有 `mah` 指令皆經使用者核准於沙盒外執行）。
- 本機推論伺服器：LM Studio 本機伺服器，綁定位址 `http://127.0.0.1:1234`（未開啟區域網路服務、未啟用 API 權杖驗證），載入非思考型指令模型 `qwen2.5-7b-instruct-1m`。
- 本機設定檔：`C:\Users\<user>\AppData\Local\zMAHarness\harness.local.toml`（修改前先備份為 `harness.local.toml.bak`）：
  - `[adapters].enabled` 加入 `"openai-api"`，其餘欄位保持不變。
  - 新增 `[api]`（`max_output_tokens = 8192`、`connect_timeout_s = 10`）與 `[api.providers.lmstudio]`（`kind = "lmstudio"`、`base_url = "http://127.0.0.1:1234/v1"`），未寫入任何金鑰。

## 核准依據

S5 在對話中以原生互動卡片提出單檔 `mah/adapters/base.py`（92 行，4,351 bytes）的 Context-Bundle Review 協作建議：

- 【觸發原因】`T5 · 使用者主動要求`
- 【建議模型】`lmstudio:qwen2.5-7b-instruct-1m · medium`
- 【任務與範圍】`Review · Context-Bundle（本機） · mah/adapters/base.py`
- 【授權限制】`僅 1 次 · 唯讀（自動等待模型完成；派工時需核准一次沙盒外執行）`
- 無【計費】行（本地 provider，`billing_notice = null`）。

出卡後立即暫停，直到使用者明確點選「繼續協作（主控 Agent 建議：`lmstudio:qwen2.5-7b-instruct-1m · medium`）」後，才在下一輪執行 `mah card create`、`mah grant approve --via codex_prompt` 與 `mah dispatch`。

## 執行經過（S0～S10）

| 步驟 | 執行內容 | 結果 |
| --- | --- | --- |
| S0 | 4a-1 離線測試與乾淨 clone 檢查 | 事前於 `phase4a-1`（`3961358`）通過 |
| S1 | 啟動 LM Studio 本機伺服器（`127.0.0.1:1234`）並載入 `qwen2.5-7b-instruct-1m` | 伺服器執行中，`/v1/models` 已列出目標模型 |
| S2 | 備份並更新 `harness.local.toml` | 已加入 `"openai-api"`、`[api]`、`[api.providers.lmstudio]`，無金鑰 |
| S3～S4 | `python -B -m mah preflight --repo <repo> --adapter openai-api --model lmstudio:qwen2.5-7b-instruct-1m` | 結束碼 `0`；`ok: true`、`billing: "local"`、`billing_notice: null`、`adapter_executable_found: null` |
| S5 | 對 `mah/adapters/base.py` 提出 Context-Bundle Review 協作卡並暫停 | 使用者回覆同意使用建議模型 |
| S6 | `bundle create`、`bundle check`、`card create`、`grant approve --via codex_prompt`、`dispatch` | `dispatch` 結束碼 `30`；`state: "COLLECTING"`、`state_reason: "structured_result_collected"`；HTTP `200`；耗時 `11,358 ms` |
| S7 | 主控獨立查核帳本欄位、收據完整性與 Worker Findings | 全部項目符合驗收條件（詳見下節） |
| S8 | 寫入 Controller 證據檔後執行 `mah verify` 與 `mah accept --adopted 0 --total 5` | `verify` 結束碼 `0`（`SUCCEEDED` / `result_verified`，`decision: "verified"`）；`accept` 結束碼 `0`（`ACCEPTED`） |
| S9 | 再次執行 `mah collect api-8d1f3ea7f54541b3aa631e04d4841135` | 結束碼 `0`；狀態維持 `SUCCEEDED` / `ACCEPTED`，未發出新推論請求（伺服器僅見 1 筆 `/v1/chat/completions`） |
| S10 | 使用者關閉 LM Studio 本機伺服器後，沙盒外重跑 S4 的 `mah preflight` | 結束碼 `30`；`ok: false`；原因「找不到本機模型伺服器（127.0.0.1:1234），請先在 LM Studio 開啟本機伺服器」；帳本 Runs（15）與 Grants（15）筆數及既有 Grant 狀態皆未變動 |

## 派工摘要與收據查核（S6～S8）

- **Run ID**：`api-8d1f3ea7f54541b3aa631e04d4841135`
- **Card ID / Grant ID**：`card-419df268c0dd44c9a57a47207990c0bc` / `ef0c27b6883447479a5e266864d5145e`（`max_dispatches = 1`，派工後 `used_dispatches = 1`、`status = "EXHAUSTED"`）
- **請求目標**：`adapter = "openai-api"`、`model_requested = "lmstudio:qwen2.5-7b-instruct-1m"`、`effort_requested = "medium"`、`structured_output = "json_schema_strict"`
- **最終狀態**：`state = "SUCCEEDED"`、`state_reason = "result_verified"`、`verification.decision = "verified"`、`acceptance_status = "ACCEPTED"`
- **HTTP 與耗時**：`http_status = 200`、`finish_reason = "stop"`、`wall_milliseconds = 11358`
- **Token 統計**：`prompt_tokens = 1664`、`completion_tokens = 640`、`total_tokens = 2304`（原始回應另含 `completion_tokens_details.reasoning_tokens = 0`）
- **帳本欄位核對**：
  - `runs.pid = null`、`runs.exit_code = null`、`runs.cli_version = null`、`runs.effort_observed = null`
  - `runs.model_observed = "qwen2.5-7b-instruct-1m"`
  - `runs.conversation_id = "api:api-8d1f3ea7f54541b3aa631e04d4841135"`（與 `api.capture.json` 的 `observation.conversation_id` 一致）
  - `observation.response_id = "chatcmpl-2lx4avuutkf1rlxsg7uim8"`（只記於收據，不進帳本 `conversation_id`）
- **收據與安全核對**：
  - Run 目錄（`C:\Users\<user>\AppData\Local\zMAHarness\state\runs\api-8d1f3ea7f54541b3aa631e04d4841135`）共 10 個檔案齊全：`task.md`、`invocation.json`、`api.request.json`、`api.response.raw`、`api.process.json`、`api.capture.json`、`events.jsonl`、`result.json`、`DONE`、`verify.json`。
  - `capture_matches(run_dir, run_row, result_sha256)` 實測為 `True`；`mah verify` 通過 `api_capture_integrity` 與所有雜湊核對。
  - `api.request.json` 頂層鍵僅含 `max_tokens`、`messages`、`model`、`response_format`、`stream`，無任何工具相關鍵（`tools`、`tool_choice`、`functions`、`function_call`、`plugins`、`web_search_options`）。
  - `api.process.json` 回應標頭僅含白名單鍵 `content-type: application/json; charset=utf-8`（無 `set-cookie`）；所有收據檔皆不含請求標頭或 `Authorization`。
  - Bundle 工作目錄前後快照雜湊相同（`f19d17696e97a1bbd8f5a60a4f7317b9408ee9eccef02679620d115caf07d8d0`），`workspace_changed = false`，派工後實測目錄仍為空。

## Worker Findings 與主控獨立查核結論

Worker 回傳 5 項 `minor` 發現，主控逐一回到 `mah/adapters/base.py` 原始碼核對：

| # | Worker 引用 | 標題（嚴重度） | 主控回源碼查核結論 | 採納 |
| --- | --- | --- | --- | --- |
| 1 | `mah/adapters/base.py:1` | `Adapter Protocol Declaration`（`minor`） | 第 1 行為模組 docstring，`@runtime_checkable class Adapter(Protocol)` 實際起於 L46–L47；屬正面確認與一般維護提醒，非程式缺陷 | 否 |
| 2 | `mah/adapters/base.py:10` | `Default AdapterPolicy Flag Values`（`minor`） | `AdapterPolicy` 起於 L11–L12，`user_configurable: bool = False` 在 L20（引用行號偏約 10 行）；預設值與註解確實一致，不需修改 | 否 |
| 3 | `mah/adapters/base.py:29` | `AdapterPolicy Flag Completeness`（`minor`） | L19–L43 共定義 11 個旗標（含 `closes_grant_on_refund`），涵蓋完整；屬正面確認與維護提醒 | 否 |
| 4 | `mah/adapters/base.py:60` | `Documentation Accuracy`（`minor`） | L60 為 `Adapter.prepare_invocation`，旗標註解在 L19–L43；確認文件註解與契約描述清楚一致，不需修改 | 否 |
| 5 | `mah/adapters/base.py:85` | `Potential Edge Cases`（`minor`） | L84–L92 為 `persist_capture` 與 `collect_saved`，確認介面契約無邊界缺陷；屬一般審查建議 | 否 |

總計查核 `reviewed_findings = 5`，採納 `--adopted 0 --total 5`，`mah accept` 結案為 `ACCEPTED`。

## V 系列待查證項目實際觀察

| # | 項目 | 4a-1 精簡 smoke 觀察結果 |
| --- | --- | --- |
| V3 | LM Studio `/v1/models` 是否列出未載入的模型；未載入時首次請求的行為 | 本次測試前已先載入 `qwen2.5-7b-instruct-1m`，`/v1/models` 確實列出該模型且 `mah preflight` 通過。未載入模型是否出現在 `/v1/models` 及未載入時首次請求行為尚未在此批實測，留待 4a-2（`mah models`）階段確認。 |
| V4 | LM Studio 模型 ID 是否可能含 `TARGET_ID` 不允許的字元 | 本次實測模型 ID 為 `qwen2.5-7b-instruct-1m`，僅含英數字、`.`、`-`，與前綴組合成 `lmstudio:qwen2.5-7b-instruct-1m` 完全符合 `ledger.TARGET_ID`。其他可能含 `@` 等字元的 LM Studio 模型 ID 留待 4a-2 `mah models --all` 確認。 |
| V5 | LM Studio 回應的 `id` 格式、是否回報 `usage` | **已確認**。原始回應 `id` 為 `chatcmpl-2lx4avuutkf1rlxsg7uim8`（`chatcmpl-<隨機英數>`），`model` 與 `system_fingerprint` 皆為 `qwen2.5-7b-instruct-1m`，且完整回報 `usage`（`prompt_tokens`、`completion_tokens`、`total_tokens` 與 `completion_tokens_details.reasoning_tokens`）。額外觀察：非思考型模型仍在 `choices[0].message` 附帶 `"reasoning_content": ""` 與 `"tool_calls": []`；Adapter 正確將空陣列 `tool_calls` 視為正常回應、將空字串 `reasoning_content` 判定為 `reasoning_field_present: false`。 |
| V7 | LM Studio 本機伺服器的預設綁定位址、是否有 API 權杖選項 | 本次本機伺服器綁定於 `http://127.0.0.1:1234`（僅 loopback，不開啟區域網路服務，未啟用 API 權杖驗證），與規格 §2.1 設定一致。 |
| V8 | Windows 沙盒是否以 10013 擋 loopback | **於 Antigravity 環境確認**：Antigravity Windows 沙盒以 `WinError 10013` 阻擋 loopback，因此本次 `mah` 指令於沙盒外執行；S10 關閉伺服器後於沙盒外重跑 `mah preflight` 觸發連線被拒（`10061`），正確擋下並回報「找不到本機模型伺服器（127.0.0.1:1234）…」。Codex Desktop Windows 沙盒內的實際行為留待 Codex 主控實測（10061 與沙盒內 10013 分流已由離線測試涵蓋）。 |

註：為確保 S9 驗收條件「伺服器端只有一筆 `/v1/chat/completions` 請求」，本次未對不存在模型送出額外推論請求；V1、V2、V6、V12、V13 依規格留待 4a-2 或對應 provider 的 smoke 階段查證。

## 去識別化

本文件路徑中的本機使用者名稱一律以 `<user>` 取代；不記錄任何金鑰、憑證或私人專案資訊。

---

# openai-api 真實 Smoke Test（4a-2：3d 整合與 LM Studio）

## 目的與範圍

依第 4 階段規格（`spec-api-worker.md` §9.3，步驟 0～16 與 9 條驗收條件）在 `phase4a-2` 分支（基準 commit `3a62f26`）對 `openai-api` 執行免費的本機 LM Studio 真實 smoke。與 4a-1 精簡版的差異是這次經過 `mah models`、`models.local.toml` 別名與 `mah route` 出卡，並加測服務關閉、`FAILED_PRE_SUBMIT` 退款關閉 Grant、停用 `openai-api` 的基準比對，以及思考型模型（步驟 16）。

主控分兩段：步驟 0～14 由 Codex 主控執行，用量耗盡後由 Claude 主控接手步驟 15、16、驗收條件 7 與本紀錄。全程不修改程式碼；`harness.local.toml`、`models.local.toml` 的每次變更都由使用者親手完成。

## 環境與設定

- 作業系統與執行環境：Windows 11、PowerShell 7、Python 3.13（只使用標準函式庫）。
- 沙盒：Codex 沙盒以 `WinError 10013` 擋 loopback；所有會連本機伺服器、寫入帳本的 `mah` 指令都在沙盒外執行。
- 本機推論伺服器：LM Studio 0.4.28+2，綁定 `http://127.0.0.1:1234`，未開啟「在區域網路上提供服務」。
  - 步驟 0～15：`qwen2.5-7b-instruct-1m`（Qwen2 7B，4.68 GB，非思考型）。
  - 步驟 16：`qwen/qwen3-8b`（思考型），LM Studio 載入 context 為 8192。
- `harness.local.toml`：`adapters.enabled` 含 `"openai-api"`，並有 `[api.providers.lmstudio]`（`kind = "lmstudio"`、`base_url = "http://127.0.0.1:1234/v1"`）；未寫入任何金鑰。
- `models.local.toml`：別名 `qwen`、`本地qwen`，key `local-qwen25-7b`，`billing = "local"`、`efforts = ["medium"]`、`alias_effort = "medium"`，route 為 `openai-api` / `provider_kind = "lmstudio"` / `id = "qwen2.5-7b-instruct-1m"` / `quota = "local:lmstudio"`。

## 規格勘誤

1. **dispatch 到 `COLLECTING` 的結束碼是 30，不是 0。** 規格 §9.3 步驟 10 的預期「結束碼 0」不正確；`COLLECTING` 本來就以結束碼 30 交給主控查核（`verify` 通過後才進入 `SUCCEEDED`）。步驟 10 以結束碼 30、`COLLECTING`／`structured_result_collected` 判為通過。
2. **驗收條件 5 改寫為「沙盒外擋；沙盒內放行並標 `needs_unsandboxed_dispatch`；Run 與 Grant 不變」。** 依據：`mah/adapters/api_providers.py` 在 `sandbox_redirect_detected` 時刻意放行 `permission_denied`（規格 §5.2 D14 允許沙盒的 10013），規格 §9.3 步驟 14 與條件 5 要求沙盒內也擋，兩處互相矛盾。V8 已確認 Codex 沙盒對 loopback 一律回 10013，沙盒內無法分辨「服務沒開」與「被沙盒擋」，因此放行並標示需沙盒外派工是合理設計。依此改寫後條件 5 記為通過。

## 執行經過（步驟 0～16）

| 步驟 | 執行內容 | 結果 |
| --- | --- | --- |
| 0 | 離線測試：工作樹與乾淨 clone 各跑 V1（29 項）與 V2（587 項） | 4 次全綠（工作樹 9.3 秒／372.3 秒；乾淨 clone 9.2 秒／320.7 秒） |
| 1～3 | 【使用者】安裝 LM Studio、載入 `qwen2.5-7b-instruct-1m`、開伺服器；修改 `harness.local.toml` | 完成；API 權杖選項經使用者回報輸入框只有提示文字，**未能確認有無此選項** |
| 4 | `mah models --refresh --all` | 第一次 `lmstudio` 為 `unknown`／`models_request_failed`（直接 GET 在沙盒外是 10061，伺服器當時其實沒在聽；沙盒內是 10013）。使用者重啟伺服器後重試：結束碼 0、`lmstudio` 偵測 `ok`（2 個模型），未分級清單含 `lmstudio:qwen2.5-7b-instruct-1m` 與 `lmstudio:text-embedding-nomic-embed-text-v1.5` |
| 5 | 【使用者】建立 `models.local.toml` | 完成 |
| 6 | `mah models` | 結束碼 0；`local-qwen25-7b` 的 route `available: true`、ID `lmstudio:qwen2.5-7b-instruct-1m`；目錄覆寫警告為空；額度項目只有 `agy:claude`、`agy:gemini`、`chatgpt`、`claude`，沒有 `local:lmstudio` |
| 7 | `mah preflight --adapter openai-api --model lmstudio:qwen2.5-7b-instruct-1m` | 結束碼 0；`ok: true`、`billing: "local"`、`billing_notice: null`、`sandbox_redirect_detected: false` |
| 8 | `mah route` 三條路徑 | (a) `--override qwen --card-effort low`（不傳 `--adapter`）與 (b) `--override lmstudio:qwen2.5-7b-instruct-1m --adapter openai-api`：`ok: true`，`recommended` 為 `openai-api`／`lmstudio:qwen2.5-7b-instruct-1m`／`medium`／`billing: "local"`／`billing_notice: null`，`display` 為 `lmstudio:qwen2.5-7b-instruct-1m · medium`；(c) 加 `--mode worktree`：結束碼 30、`ok: false`、原因「openai-api 不支援 worktree 模式」 |
| 9 | 依 (a) 對 `mah/adapters/base.py`（92 行，4,351 bytes）出 Context-Bundle Review 卡並暫停 | 使用者回覆同意。卡片畫面文字沒有留在證據目錄，只以帳本核准紀錄（`approved_via = codex_prompt`、`approval_evidence = codex_desktop_decision`）為憑 |
| 10 | `bundle create`、`card create`、`grant approve --via codex_prompt`、`dispatch` | 結束碼 30（見勘誤 1）；`COLLECTING`／`structured_result_collected`；Run 目錄 9 個檔案齊全（`task.md`、`invocation.json`、`api.request.json`、`api.response.raw`、`api.process.json`、`api.capture.json`、`events.jsonl`、`result.json`、`DONE`） |
| 11 | 主控獨立查核收據與帳本 | 13 項檢查全部通過（見驗收條件 2） |
| 12 | `verify` 再 `accept` | `verify` 為 `verified`、`SUCCEEDED`／`result_verified`，`verify.json` 寫入；`accept` 為 `ACCEPTED`（`reviewed_findings = 0`，Worker 無具體發現） |
| 13 | 再執行一次 `mah collect` | 結束碼 0；帳本列、Grant、收據雜湊皆不變，狀態維持 `SUCCEEDED`／`ACCEPTED`；使用者查 LM Studio 紀錄，當日只有 1 筆 `POST /v1/chat/completions`（20:16:51） |
| 14 | 【使用者】關閉伺服器；沙盒內外各跑一次 `preflight` 與 `route` | 沙盒外：兩者結束碼 30、`ok: false`、原因「找不到本機模型伺服器（127.0.0.1:1234）…」。沙盒內：兩者結束碼 0、`ok: true`、`needs_unsandboxed_dispatch: true`、`sandbox_redirect_detected: true`（見勘誤 2）。帳本 Runs 18、Grants 18、已用派工 18 前後不變 |
| 15 | 伺服器維持關閉，刻意略過 `route`，出新卡派工 | 使用者回覆同意後派工：結束碼 20、`FAILED_PRE_SUBMIT`／`process_not_started`（`WinError 10061`，`launch_error = request_not_sent`，`http_status = null`）；Grant `CLOSED`、`used_dispatches = 0`；用同一 Grant 再派工結束碼 12（「Grant has expired or closed」），沒有新增 Run 或 Grant（帳本 Runs 19、Grants 19）。依規格暫停，不重新出卡、不執行 `resolve` |
| 16 | 換思考型 `qwen/qwen3-8b`，未分級覆寫出新卡派工一次 | `route`／`preflight` 通過，派工到達 `COLLECTING`，詳見下節 |

## 步驟 15：Run 與 Grant

- Run：`api-cbac5b931ac64dc08b45095f98db9946`；Card：`card-7ba13a5073e8443f8b841a13eb656680`；Grant：`4e006ca3234144bbb039193615e9dc13`（`max_dispatches = 1`）。
- Run 目錄只有 `task.md`、`invocation.json`、`api.request.json`、`api.response.raw`、`api.process.json`、`api.capture.json`、`events.jsonl`；沒有 `result.json` 與 `DONE`。
- `workspace_changed = false`，`pid`、`exit_code`、`model_observed` 皆為 null。
- 這個 Run 停在 `FAILED_PRE_SUBMIT`，依規格不執行 `resolve`。

## 步驟 16：思考型模型（D13 的依據）

- 路由：`mah route --override lmstudio:qwen/qwen3-8b --adapter openai-api`（`--card-effort medium`）→ `ok: true`，`recommended.model = "lmstudio:qwen/qwen3-8b"`、`effort = "medium"`、`status = "unclassified"`、`family = null`、`billing = "local"`、`billing_notice = null`。模型 ID 含 `/`，路由、卡片與派工都接受。
- Run：`api-91b1e8f761844896abe0fa4462f1f50f`；Card：`card-e93612966b304ab09b9f2b1df0497282`；Grant：`9f4d72a2d6b84efda52e4e5deae19fa2`。任務、檔案與步驟 10 相同（同一份 `base.py` 與指示）。
- 結果：結束碼 30，`COLLECTING`／`structured_result_collected`，`http_status = 200`，耗時 25,649 ms。**不是 `FAILED`／`schema_invalid`。**
- 請求：`response_format` 為 `json_schema`、`strict = true`，`max_tokens = 8192`，沒有工具相關鍵。
- 回應記錄：
  - `<think>` 是否進入 `content`：**否**（`content` 2,004 字元，開頭即 JSON，不含 `<think>` 或 `</think>`）。
  - `reasoning_content`：**有**（5,321 字元，內容為英文推理過程）；`reasoning` 欄位：無。`observation.reasoning_field_present = true`。
  - `finish_reason = "stop"`，沒有被截斷。`usage`：`prompt_tokens = 1742`、`completion_tokens = 1518`（其中 `reasoning_tokens = 1047`）、`total_tokens = 3260`。
  - `model_observed = "qwen/qwen3-8b"`，`conversation_id = "api:api-91b1e8f761844896abe0fa4462f1f50f"`。
- `json_schema_strict` 是否抑制思考：**沒有**。仍產生 1,047 個思考 token；`<think>` 沒有進 `content`，是因為 LM Studio 把思考內容拆到 `reasoning_content`。拆分是否受 LM Studio 的推理解析設定影響，本次未測，也沒有測關閉思考的請求參數。
- Worker 的 3 項 `major` 發現，主控回原始檔核對後全部不成立：第 107 行超過檔案總長 92 行；第 30 行與第 42 行是註解（`user_configurable` 在第 20 行、`run_id_prefix` 在第 40 行），並非所述缺陷；`prepare_invocation` 的 `requirements` 在 `Protocol` 簽名（L62）中，不屬於驗證邏輯。這是模型品質問題，不是 harness 問題。
- 依指示不重試。收尾：主控以 3 項發現都已回原始檔核對的證據檔執行 `verify`（`verified`，`reviewed_findings = 3`），再以 `reject-result` 記錄拒絕。Run 最終為 `SUCCEEDED`／`result_verified`，`acceptance_status = REJECTED`，沒有採納任何發現。
- 額外的手動探測（不經 `mah`，沒有 Run 與帳本變動）：對伺服器 `POST /v1/chat/completions` 送一個不存在的模型名（`max_tokens = 1`），見 V12。這次探測讓 LM Studio 多跑了 1 個 completion token。

## 驗收條件逐條結果

| # | 條件 | 結果 | 證據 |
| --- | --- | --- | --- |
| 1 | 經別名與 `mah route` 出卡，到達 `COLLECTING`，`verify` 為 `verified`，並記錄採納 | **通過** | 步驟 6、8a、10、12：Run `api-ca1ae520d97b45e39665fb201715bac0` 為 `SUCCEEDED`／`result_verified`，`acceptance_status = ACCEPTED` |
| 2 | 收據與帳本 | **通過** | 步驟 11 的 13 項檢查全部為真：`exit_code`、`pid`、`cli_version` 為 null，`model_observed = "qwen2.5-7b-instruct-1m"`；`conversation_id = "api:<run_id>"` 且與 `api.capture.json` 一致；檔案齊全、雜湊一致、`capture_matches` 為真；`api.request.json` 無工具鍵，`api.process.json` 回應標頭只有 `content-type`；收據不含請求標頭或 `Authorization`；`workspace_changed = false`（派工前後雜湊 `c50ffb14…37b4e3d2b` 相同） |
| 3 | 3d 整合 | **通過** | 步驟 6：本機覆寫模型 `available: true`；步驟 8a：不傳 `--adapter` 的別名展開為 `lmstudio:qwen2.5-7b-instruct-1m`、`effort = medium`；步驟 8c：`--mode worktree` 被拒（結束碼 30） |
| 4 | 不重送 | **通過** | 步驟 13：重複 `collect` 後帳本、Grant、收據不變；使用者確認伺服器紀錄只有 1 筆推論請求 |
| 5 | 服務沒開時 `preflight` 與 `route` 擋下，沒有 Run、沒有消耗 Grant | **通過（依勘誤 2 的改寫）** | 步驟 14：沙盒外兩者結束碼 30、`ok: false`；沙盒內放行並標 `needs_unsandboxed_dispatch: true`；帳本 18／18／18 前後不變，Run 與 Grant 無變動 |
| 6 | 確定沒送出時 Run 為 `FAILED_PRE_SUBMIT`、Grant 為 `CLOSED`，同一 Grant 無法再派工 | **通過** | 步驟 15：`FAILED_PRE_SUBMIT`／`process_not_started`、Grant `CLOSED` 且 `used_dispatches = 0`、再派工結束碼 12 |
| 7 | 未啟用 `openai-api` 後，`mah route` 一般輸出與 Doctor 額度摘要與基準相同 | **通過（附註）** | 見下節 |
| 8 | 每次派工都先出卡、等到使用者回覆才執行 | **通過** | 步驟 10、15、16 都在對話出卡後暫停，收到使用者「繼續協作」的回覆才建卡、核准、派工；步驟 10 的卡片文字未留存（見步驟 9） |
| 9 | 記錄 V3、V4、V5、V6、V7、V8、V12、V13 | **通過** | 見「V 系列待查證項目實際觀察」 |

## 驗收條件 7：停用 `openai-api` 的基準比對

- 做法：使用者從 `adapters.enabled` 暫時移除 `"openai-api"`（`[api.providers.lmstudio]` 保留）；主控用 `git worktree` 在 `%TEMP%` 建立 `7b0f6c9`，不切換目前的 checkout。以同一份設定，對兩邊各跑 `mah route --task review --level light --mode bundle --controller claude` 與 `doctor.ps1`／`models_report`，比較後移除 worktree，並請使用者改回設定。基準用 `7b0f6c9` 的實際輸出，而不是 fixture。
- `mah route`：決策欄位（`ok`、`card`、`recommended`、`alternate`、`reasons`、`needs_unsandboxed_dispatch`）兩邊完全相同。在真實設定下，兩邊只有 `catalog.local_overrides` 與 `warnings` 不同，因為 `models.local.toml` 含 `openai-api` 路由，`7b0f6c9` 不支援，會整份忽略並多一條警告。為排除這個干擾，另用只含 `harness.local.toml`、沒有 `models.local.toml` 的暫存 `LOCALAPPDATA` 再比一次，快取暖機後 `mah route` 輸出逐位元組相同。
- Doctor 額度摘要：兩邊都是 `額度 chatgpt ok（6%/17%）、claude ok（24%/23%）`，沒有 `local:*` 或 `api:*`。
- 附註：`models_report` 的偵測欄位在目前分支多一個 `openai-api disabled`（`7b0f6c9` 沒有）。這屬於 4a-2「沒有目錄 route 時也列出 `openai-api`」的預期行為，不在額度摘要內，這裡如實記錄。
- 附註：`7b0f6c9` 的 `doctor.ps1` 在 worktree 無法完整通過，因為 `zmaharness.pth` 指向主副本、worktree 沒有 `.local\settings.json`；這是環境因素，不影響模型與額度那一行。
- 附註：「openai-api 未啟用，已略過 api.providers 設定」這條警告只出現在 `mah models`，這次的 `mah route` 與 Doctor 輸出裡沒有。

## 沙盒內 `mah models --refresh --all` 不返回：既有問題，另開一批修（已修，待沙盒實測）

- 現象：在 Codex 沙盒內，伺服器關閉時執行 `python -B -m mah models --refresh --all`，60 秒內沒有任何輸出，被監督程式終止（`phase4a-2`：60.018 秒；步驟 4 第一次曾超過 3 分鐘），設定的整體逾時上限是 25 秒。
- 結論：**這是既有問題，不是 4a-2 引入**，不擋 4a-2。`main` 的 `7b0f6c9` 同樣重現（60.035 秒，stdout 為 0 位元組）。
- 堆疊（`faulthandler`，30 秒時傾印）：主執行緒在 `model_detect.py:154` 的 `update_routing_cache` 等待 `_CACHE_LOCK`（由 `models_report:766` 呼叫）；偵測工作執行緒在 `detect_adapters:383 → update_routing_cache:157 → write_routing_cache:146 → atomic_io.atomic_write:11 → tempfile.NamedTemporaryFile → _mkstemp_inner:256 os.open`。也就是持有共用鎖時寫入快取，繞過了整體逾時。
- 僅為推論：Python `tempfile` 在 Windows 遇到 `PermissionError` 會重試，可能與沙盒的寫入限制互動；未做獨立的權限迴圈實驗。
- 處理：在同一分支的後續 commit 修正（`atomic_write` 改為自行產生隨機檔名、`os.open` 加 `O_EXCL` 只試一次，失敗立即拋出；路由快取寫入遇 `OSError` 本來就會略過）。離線測試已覆蓋，Codex 沙盒內的實測等 Codex 恢復後另外做，尚未驗證。證據見 smoke 暫存目錄的 `step14-main-comparison.json` 與 `step14-main-faulthandler.stderr.log`。

## V 系列待查證項目實際觀察

| # | 項目 | 4a-2 觀察結果 |
| --- | --- | --- |
| V3 | LM Studio `/v1/models` 是否列出未載入的模型；未載入時首次請求的行為 | 部分確認。載入 Qwen3 後，`/v1/models` 同時列出 `qwen/qwen3-8b`、`qwen2.5-7b-instruct-1m` 與 `text-embedding-nomic-embed-text-v1.5`；步驟 4 時列出的也包含 embedding 模型，所以清單不只含目前載入的聊天模型，`mah` 把它們都列為未分級。各模型當下是否已載入，本次沒有從 LM Studio 端逐一確認；「未載入時首次請求的行為」沒有測。 |
| V4 | LM Studio 模型 ID 是否可能含 `TARGET_ID` 不允許的字元 | 已確認可能含 `/`。`qwen/qwen3-8b` 組成 `lmstudio:qwen/qwen3-8b` 後，`route`、`preflight`、`card create`、`grant approve`、`dispatch` 與帳本都接受。 |
| V5 | 回應 `id` 格式、是否回報 `usage` | 已確認。`id` 為 `chatcmpl-<隨機英數>`（例如 `chatcmpl-bk7r50dxlf4cnwggxwdrei`），`usage` 完整（步驟 10：`prompt_tokens = 1739`、`completion_tokens = 146`、`total_tokens = 1885`）；思考型模型另帶 `completion_tokens_details.reasoning_tokens`。 |
| V6 | 推論型本地模型的思考內容放在哪裡、能否以參數關閉 | 放在 `choices[0].message.reasoning_content`（沒有 `reasoning` 欄位），`content` 保持乾淨。能否以請求參數關閉，本次沒有測。非思考型模型也會回 `reasoning_content: ""`，`reasoning_field_present` 為 false。 |
| V7 | 預設綁定位址、是否有 API 權杖選項 | 預設 `http://127.0.0.1:1234`，「在區域網路上提供服務」維持關閉，與規格 §2.1 一致。API 權杖選項有無，使用者只看到輸入框提示文字，**仍未確認**。 |
| V8 | Codex Windows 沙盒是否以 10013 擋 loopback | 已確認。沙盒內對 loopback 的連線一律回 `WinError 10013`；沙盒外伺服器關閉時是 `10061`。影響見勘誤 2。 |
| V12 | 對不存在模型的回應狀態碼與本體格式 | 已確認，而且和 §6.2 的 404 比對器假設不同：對 `zmah-nonexistent-model-probe` 送 `POST /v1/chat/completions`，LM Studio 回 HTTP 200，並且用目前載入的模型（`qwen/qwen3-8b`）回答（`finish_reason = "length"`、`completion_tokens = 1`）。**LM Studio 不會對不存在的模型回 404。** |
| V13 | `json_schema` 約束是否抑制 `<think>` | 沒有抑制思考（1,047 個思考 token），但思考內容被 LM Studio 拆到 `reasoning_content`，`content` 沒有 `<think>`，所以不會被判 `schema_invalid`。見步驟 16。 |

規格列的其他 V 項目本次沒有專門測：V1（Ollama）、V2（`json_object`）屬於其他 provider 或 4b；V9～V11 屬於 4b。

## 合併前建議

1. **V12 的 404 比對器對 LM Studio 不會觸發**：打錯模型名時，LM Studio 會悄悄用目前載入的模型跑完。已在後續 commit 修正：`openai-api` 在 HTTP 200 後比對回應的 `model` 與核准模型（去掉 `<provider>:` 前綴、忽略大小寫）；本機 kind（`lmstudio`、`ollama`）不一致時判 `FAILED`／`model_mismatch`，不寫 `result.json` 與 `DONE`、不重試、Grant 不退回；雲端 kind 與缺 `model` 欄位只記錄。`api.capture.json` 的 `observation.model_match` 為 `match`、`mismatch` 或 `unknown`。
2. **規格需要更新**：勘誤 1、2 要寫回 `spec-api-worker.md`；README 的「Worker 驗收狀態」只寫實際驗收到的 provider（LM Studio 的非思考型與思考型各一次）。
3. **步驟 16 的 Run**：已 `verify` 並 `reject-result`，最終為 `SUCCEEDED`／`REJECTED`，不再擋後續派工。
4. **沙盒 hang**：已在後續 commit 修正（見上節），Codex 沙盒內的實測等 Codex 恢復後另外做。
5. **小項**：LM Studio 的 embedding 模型會出現在未分級清單；設定的 `max_output_tokens = 8192` 與這次載入的 context 8192 相同，本次沒出問題（prompt 1,742、completion 1,518），但較長的輸入可能超出。

## 去識別化（4a-2）

本節路徑中的本機使用者名稱一律以 `<user>` 取代；不記錄任何金鑰、憑證或私人專案資訊。
