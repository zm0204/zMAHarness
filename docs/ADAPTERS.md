# 新增 Adapter

本文說明如何為 zMAHarness 新增一個 Worker Adapter。新增 Adapter 只需要新的 Adapter 模組與一筆 registry 註冊，不需要修改 `cli.py`、`ledger.py`、`run_manager.py`、`verifier.py` 或 `config.py`。

> 注意：新的 Adapter 一律實作下方的 Protocol，並經由 `RunManager.dispatch` 派工。`mah/fake_adapter.py` 的 `FakeAdapter` 是自帶 `dispatch` 流程的舊式測試替身，不在 Protocol 的適用範圍內，請勿參考它的寫法。

## 1. 實作 Adapter 介面

介面定義在 [`mah/adapters/base.py`](../mah/adapters/base.py) 的 `Adapter`（`typing.Protocol`，可用 `isinstance` 檢查）。`RunManager.dispatch` 依序呼叫下列成員：

| 成員 | 契約 |
| --- | --- |
| `id` | Adapter 名稱，寫入帳本 `runs.adapter` 與卡片目標，必須與註冊名稱相同。 |
| `manager` | 綁定的 `RunManager`。`dispatch` 會拒絕綁定其他 Manager 的實例。 |
| `prepare_invocation(...)` | 在預留 Grant 之前驗證輸入，建立固定的啟動計畫。正式模型派工須等到啟動權核銷。此步驟可執行版本、參數等檢查。Codex 的工具宣告探測只使用本機替身、假金鑰與合成提示。回傳物件須提供 `workspace_kind`、`cwd`、`timeout_s`。拒絕時丟出 `LedgerError`。 |
| `launch(plan)` | 先呼叫 `manager.claim_launch(run_id, invocation=...)`，再啟動 Worker 一次。這是唯一可以啟動 Worker 的地方。 |
| `observe(handle)` | 等待 Worker 結束或達到核准期限，回傳觀測結果，不得發布結果。 |
| `persist_capture(handle, capture)` | 把觀測結果封存到 Run 目錄，讓復原時不必重新啟動。 |
| `collect_saved(run_id, **options)` | 只讀取已封存的觀測，推進 Run 狀態並回傳摘要。不得啟動 Worker。CLI 的 `resolve` 與 `collect` 也會呼叫它。 |

另外提供一個工廠函式 `factory(manager, config) -> Adapter`，從本機設定建立實例。例如 `AgyPrintAdapter.from_config` 會在這裡解析 `agy_command` 的路徑。

**執行檔解析。** 以名稱查找 Worker 執行檔時，請用 [`mah/executable_path.py`](../mah/executable_path.py) 的 `which`，不要用 `shutil.which`：Windows 上的 `shutil.which` 會先搜尋目前目錄，目標專案放一個同名 `.exe` 就會被當成 Worker 執行。`which` 只走 PATH 的絕對路徑項目，略過 `.`、相對路徑與目前目錄。Adapter 若提供 `find_executable()`，`RunManager.dispatch` 會在呼叫 `prepare_invocation`（也就是探測）之前確認解析結果不在 `repo_root`、工作目錄或 `worktree_root` 內，否則以結束碼 14 拒絕；`mah preflight` 也做同樣的檢查。

## 2. 填寫 AdapterPolicy

`AdapterPolicy` 是 frozen dataclass。帳本、Run Manager 與 CLI 只看這些旗標，不再比對 Adapter 名稱。所有預設值都是 `False`／`None`，與帳本中未註冊名稱（例如舊紀錄）原本的行為相同。

| 旗標 | 意義 |
| --- | --- |
| `user_configurable` | 可出現在本機 TOML 的 `adapters.enabled` 與 `defaults.*.adapter`。僅供測試或內部使用的 Adapter 設為 `False`。 |
| `requires_dispatch_scope` | 卡片與 Grant 必須綁定逾時、工作目錄與任務 SHA-256；啟動時必須提供綁定的 invocation。 |
| `attended_approval_only` | 非 `codex_prompt` 核准時，只接受 `manual_cli` 加互動終端確認。 |
| `window_approval` | 本機 Windows 核准視窗可核准只針對此類 Adapter 的卡片（目前僅供合成測試）。 |
| `replays_structured_output` | 結構化輸出衝突的 FAILED Run 可從封存收據重收集。 |
| `refunds_unstarted_process` | 帶有綁定收據雜湊時，`process_not_started` 可退回派工額度。 |
| `gui_submission` | GUI 型 Adapter：LAUNCHING 的 Run 可憑 `gui_not_submitted` 取消。 |
| `template_verified` | 只能由模板 Verifier 判定成功；採納總數須與已驗證結果相符。 |
| `run_id_prefix` | CLI 產生 Run ID 的前綴，格式為 `<prefix>-<uuid4 hex>`。 |
| `allows_delegate_implement` | 正式 Worker 只有 `claude-print` 啟用此旗標。內部測試替身 `fake` 也啟用。沒有此旗標的 Adapter 會在 `delegate-implement` 卡片建立時以結束碼 2 拒絕，在核准或預留時以結束碼 10 拒絕。 |
| `implements_by_proposal` | 模型不能碰檔案，只回傳修改，由 mah 套用。只有 `codex-exec` 啟用，而且只限 `mah joint` 與 `mah team` 的卡片，`mah delegate` 和 `mah route` 的委派實作仍只用 `claude-print`。見[提案式實作](#提案式實作)。 |

## 3. 註冊

正式 Adapter 在 [`mah/adapters/registry.py`](../mah/adapters/registry.py) 加入：

- `ADAPTER_POLICIES[name]`：政策。
- `ADAPTER_FACTORIES[name]`：工廠函式。只有能經由 CLI `dispatch` 派工的 Adapter 才註冊工廠，CLI 的 `--adapter` 選項由此產生。
- `CAPTURE_CHECKS[name]` 與 `CAPTURE_REASONS[name]`（選用）：收據完整性檢查與失敗時的原因字串，見下一節。
- `EXECUTABLE_LOOKUPS[name]`（選用）：`lookup(config) -> 路徑或 None`，供 `mah preflight` 唯讀確認 Worker 執行檔，不得執行它。
  `EXECUTABLE_MISSING_REASONS[name]`（選用）提供找不到時給使用者看的一句話。
- `REFUSED_MODELS[name]`（選用）：`(模型 ID 前綴, 原因)`，前綴不分大小寫，原因可用 `{adapter}`、`{model}`。
  `register(refused_models=...)` 會檢查格式：前綴必須是由非空字串組成的非空 tuple（不能是單一字串，也不能有空字串），
  原因是字串或 `None`；不合格式時丟出 `TypeError`／`ValueError`，而且不寫入任何註冊表。原因只替換 `{adapter}`、`{model}`，
  其他大括號原樣保留，不會拋出例外。卡片建立以結束碼 2 拒絕，
  `mah preflight --model` 把原因列入 `reasons`（模型 ID 不符合卡片建立的格式時，也會回報不 ok）；Adapter 的 `prepare_invocation` 應呼叫 `refused_model_reason` 並同樣以結束碼 2 拒絕，
  讓舊卡也在探測與預留 Grant 之前被擋下。目前 `agy-print` 拒絕 `gemini-pro-orchestrator-`：Orchestrator 會自行派出子代理，
  `--settings` 的 deny 規則能否約束子代理尚未驗證。
- `MODEL_LISTERS[name]`（選用）：`lister(config, executable) -> ListResult(status, ids, efforts, detail)`，供 `mah models` 與 `mah route` 唯讀偵測帳號可用模型（不推論；失敗時回傳 `status="unknown"`，路由採 fail-open）。目前 `agy-print`、`codex-exec` 已註冊；`claude-print` 使用伺服器端別名（`sonnet`、`opus`），刻意不註冊。
- `WORKSPACE_SUPPORT[name]`（選用）：`frozenset({"bundle", "worktree"})` 的子集，供 `mah route` 做模式篩選；未註冊預設同時支援 `bundle` 與 `worktree`。這是安全屬性，由程式註冊表維護，不放進模型目錄檔。目前 `agy-print`、`codex-exec` 和 `openai-api` 註冊為 `frozenset({"bundle"})`。`register(workspace_support=...)` 會檢查其為 `{"bundle", "worktree"}` 的子集，`unregister(name)` 會連同上述表一併移除。

工廠與檢查函式請在函式內延遲 import Adapter 模組，避免 registry 載入時就載入 Worker 實作或造成循環 import。測試中可以用 `registry.register(...)` 與 `registry.unregister(...)` 暫時註冊。

**未知的 Adapter 名稱。** 入口已經會拒絕未註冊的名稱：本機設定的 `adapters.enabled` 只接受 `user_configurable` 的名稱，
卡片目標必須是已啟用的 Adapter，`dispatch` 與 `preflight` 的 `--adapter` 只接受有工廠的名稱。`policy_for` 對未註冊名稱回傳的
`DEFAULT_POLICY` 只用在讀取帳本裡的舊紀錄，讓舊 Run 仍可查詢與收尾，不會讓新的派工通過。

### 外部 CLI Worker 的共用基底

啟動本機 CLI 子程序的唯讀 Worker，請繼承 [`mah/adapters/cli_worker.py`](../mah/adapters/cli_worker.py) 的 `CliWorkerAdapter`，
並參考 `claude-print`（[`claude_print.py`](../mah/adapters/claude_print.py)）。`agy-print`、`claude-print`、`codex-exec` 三個 Adapter 都使用這個基底；
共用的輔助函式（`InvocationPlan`、`_json`、`_response_schema`、`WORKER_ENV`……）放在 [`cli_common.py`](../mah/adapters/cli_common.py)。基底負責 InvocationPlan、工作目錄快照與基線比對、
`claim_launch`、以 stdin 傳入提示詞、Popen、逾時與終止、`persist_capture`、`collect_saved`、狀態處理與收據完整性檢查。
子類別只提供：收據檔名前綴、執行檔解析、必要參數、參數向量、唯讀參數檢查、子程序環境、輸出解析，以及收據檢查的原因字串。
基底只啟動原生 `.exe`，參數向量的第一個元素必須等於重新解析出的執行檔；不經由 `.cmd`、`.bat`、`.ps1` 或 `cmd.exe` 轉呼。
程序確定沒有啟動時，Run 記為 `SUBMISSION_UNKNOWN`（原因 `process_not_started`），Grant 不退回，由 `mah resolve <run_id> --mark-failed` 收尾。

基底另有幾個選用掛鉤，預設值不會改變 metadata、程序收據或收據的位元組（`claude-print` 沒有使用它們）：

- `argv_context(run_id, directory, cwd)`：傳給 `build_argv` 的額外參數，例如 Run 目錄或工作目錄的路徑。
- `invocation_files(run_id, template)`：在啟動前寫入 Run 目錄的檔案（`{名稱: 位元組}`），雜湊綁定在 `invocation.json` 的 `launch_files`。
- `output_files`：CLI 自己寫進 Run 目錄的檔案名稱。結束後封存進收據（`outputs_sha256`），`collect_saved` 與 `capture_matches` 都會核對雜湊。
- `normalize_capture(capture)`：解析整份收據；預設只讀 stdout。

**agy-print 只支援 Context-Bundle。** 2026-12-03 安全實測確認，agy 的唯讀模式無法把檔案讀取限制在工作區內，因此停用 Disposable Worktree。
出卡與派工會以結束碼 17 拒絕，派工在預留 Grant 前就會停止。既有 Run 的收集與收據查詢照常運作。

`agy-print` 另外用下列掛鉤保留它原本的收據位元組，新的 Adapter 通常不需要：

- `prompt_via_stdin = False`：提示詞放在參數向量最後，stdin 關閉。
- `evidence_key`、`conversation_reason`、`messages`：帳本 evidence 鍵（agy 為 `agy_capture_sha256`）、轉 RUNNING 的原因與錯誤訊息。
- `make_capture`、`process_record`、`capture_from_record`：收據資料類別與 `process.json` 的鍵。
- `not_started_outcome`、`extra_submission`、`readonly_violation`：分類規則（agy 的送出前退款、log 送出證據、delegate 例外）。
- `_spawn`、`_snapshot`、`_clock`：在呼叫當下查找 Adapter 模組的 `Popen`、`_invocation_snapshot`、`monotonic`，讓測試的 patch 目標維持有效。

agy 保留自己的 `probe`、`prepare_invocation`／`build_invocation`、`collect` 與結構化輸出 replay。

**程序樹（Windows Job Object）。** 基底在 Popen 之後立刻把 Worker 放進設了 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Job Object
（[`mah/process_tree.py`](../mah/process_tree.py)），三個 CLI Worker 都適用：逾時或 Ctrl+C 時以 `TerminateJobObject` 終止整棵程序樹，
正常結束後關閉 Job，順帶清掉 Worker 留下的孫程序；mah 本身被強制結束時，系統關閉 handle，整棵樹一起結束。
Job 建立或指派失敗時**不擋派工**，退回只終止 Worker 本身的舊行為，在 stderr 印一行警告，並把原因寫進程序收據
`<prefix>.process.json` 的 `job_object_error`（只有失敗時才有這個鍵，一般收據的鍵集合不變；`collect_saved` 照常核對）。
非 Windows 或測試替身（不是真的 `subprocess.Popen`）不建立 Job，也不記錄。Popen 回傳到指派之間有微秒級空窗，這段時間建立的孫程序可能不受管理。

**從 `.pending` 補封存（mah 被強制結束後）。** `observe` 等待中 mah 被硬中止時，`<prefix>.process.json` 不會寫出，
Worker 的輸出只留在 `<prefix>.stdout.pending`、`<prefix>.stderr.pending`。之後 `collect_saved` 找不到程序收據時，只在下列條件**全部**成立時補封存，否則照舊交給 `RunManager.collect`：

- Run 是 `RUNNING`，或因為 Worker 消失而落到 `SUBMISSION_UNKNOWN`（原因 `process_gone`）；
- 帳本記錄的 Worker 程序確定已消失（`gone`；`alive`、`unknown`、PID 被重用都不行），而且當初 claim 的 mah 程序也不在了；
- 兩個 `.pending` 都在，還沒有 `<prefix>.capture.json`；`invocation.json` 與帳本的 Run、任務、工作目錄一致。

補封存的收據是 `termination="interrupted"`、`exit_code` 與 `wall_milliseconds` 為 null，並帶 `"recovered": "pending"`（只有這條路徑才有這個鍵）；
工作目錄會重新快照，agy 照常擷取 CLI log 的送出證據。之後照一般流程收集：只有 stdout 是完整的成功 envelope、結構化結果通過 schema 與一致性檢查時，
才進 `COLLECTING`（原因 `recovered_result_collected`），成功仍由 Verifier 判定。補封存的收據和一般收據走同一套 fail-closed 判定，下列情況會先結束或改判，不會停在 `SUBMISSION_UNKNOWN`：

- 必要動作被拒絕或失敗（`required_action_denied`、`required_action_failed`）、唯讀工作目錄被改動（`readonly_violation`）時進 `FAILED`；
- agy 的 CLI log 留有送出證據（`log_submission`）時進 `TIMED_OUT`（`process_timed_out`），和逾時一樣不退回 Grant；
- codex-exec 救回的結果若 JSONL 出現工具類 item（`codex_tool_item_observed`）或 `-o` 檔與最後一則 agent message 不一致（`structured_output_conflict`），進 `FAILED`。

找不到任何送出證據時是 `SUBMISSION_UNKNOWN`（`submission_evidence_missing`），輸出不完整或不是成功 envelope 時是 `SUBMISSION_UNKNOWN`（`process_completion_unknown`）。整條路徑不會啟動任何程序。
用 `mah resolve <run_id> --mark-failed` 處理這種 Run 時，若同一次呼叫的 `collect_saved` 剛救回可驗收的結果，結果優先：Run 停在 `COLLECTING` 並在輸出加上 `resolution_notice`，不會在同一次呼叫標記失敗；確定不要這份結果，再執行一次 `--mark-failed --reason`。

### claude-print 委派實作

`mah route --task delegate_implement --mode worktree` 以唯讀方式檢查 `directory-v1` 路線。目錄候選、手打與預設回退都須通過 registry 寫入能力、啟用狀態、原生 CLI 與 `tested_cli` 的 major.minor 檢查及訂閱登入檢查，測試用的 `fake` 一律排除。

- T4 只在 `route` 的 `t4.eligible` 為 `true` 時提議。GPT／Codex 主控須有達門檻的既有額度快照，且推薦 Worker 須使用不同額度池。本機 `[triggers]` 的 `t4_delegate_enabled` 預設為 `true`，明訂 `false` 可關閉提議。門檻由 `t4_codex_used_percent` 設定，預設 70%。
- T4 只讀 ChatGPT 池的 `app_server` 快照。採用可確認仍未重設的最高用量視窗。快照須在 TTL 內，或符合既有例外，即額度吃緊或耗盡、視窗未重設、快照最多 24 小時。不同來源或池的快照會被擋下。同一來源及池的快照不含帳號資訊，因此無法偵測帳號切換。
- `mah delegate prepare --trigger T4 --controller <gpt|codex>` 重新檢查資格並要求採用正常路由的推薦。池、快照、門檻和評估時間納入卡片雜湊。`mah card create` 再讀取主控與 Worker 的快取。已知 Worker 額度用完或冷卻中時，兩個步驟都會拒絕。Worker 額度未知時可繼續檢查其餘條件。
- T5 預設走 `mah delegate prepare`，適用於使用者明確要求把具名修改委派出去。Claude 主控明確委派給 Claude 時可帶 `--controller claude`，卡片會標明兩者共用家族與額度池，以及對額度與視角的影響。每張卡都要單獨核准，核准後最多派工一次。

Worker 只有 `Read` 與 `Edit` 工具，不能執行指令，只能在可拋棄的工作區修改。交付須通過安全閘門與主控驗收，絕不自動合併。

委派實作逾時且確認程序樹清空後，Run 直接以 `FAILED`（原因 `timeout`）結案，不收集半成品，也不退回 Grant。舊的委派 `TIMED_OUT` 紀錄可用 `mah resolve <run_id> --mark-failed --reason <原因>` 收尾。必須沒有封存交付，且程序收據須屬於該 Run、確認程序樹清空並與 `capture.json` 的雜湊一致。

Windows 上的 T4、T5 委派實作各完成一次實機驗收與採納。主控為 Codex，Worker 為 Claude Code CLI `2.1.336`（`sonnet`、effort `low`）。T4 依 ChatGPT `app_server` 快取快照判斷資格，主控提議後由使用者採納。實驗時在本機調低了 `t4_codex_used_percent`，正式預設的 70% 尚未在實機觸發。被拒的卡與同家族卡均未建立 Grant，也未啟動 Worker。單次 Grant 用完後，即使換新 Run ID 仍被拒絕。採納前已在獨立目錄驗收，T4 不成立時 T5 仍可完成。來源未變時重跑 `collect` 與 `verify`，結果不變。全檔使用 CRLF 時保留 CRLF，混用換行時可能整檔轉成 LF，這些差異會計入變更行數，超過上限就會被閘門拒絕。建議出卡前先統一換行。

寫入派工允許同一 minor 版本（`2.1.x`）內的更新，minor 或 major 版本一旦變更即拒絕。實機驗收過的負例涵蓋工作區外路徑（含 UNC、裝置路徑、8.3 短名、junction／symlink）的讀寫、存取來源 repo 的 `.git`、替代資料流（ADS）、提示注入、父程序 API 金鑰不外流、中斷、高風險 finding 被安全閘門擋下，以及主控拒絕交付。Windows 的逾時只有自動化測試覆蓋。Linux 已在 WSL2 Ubuntu 26.04（ext4、Linux 原生 Claude Code `2.1.336`、`sonnet`、effort `low`）實機驗收：具名檔案編輯、工作區外的讀取與新建檔案被拒、單次核准、封存交付與獨立驗收、高風險 finding 被安全閘門擋下，以及中斷與逾時後程序樹清空。其他 Linux 發行版尚未驗證。

### 提案式實作

提案式 Worker 沒有任何工具。mah 把核准的任務和快照裡的檔案內容放進提示，模型回傳修改，mah 檢查後在可拋棄的工作副本套用。之後的收集、範圍比對、閘門、封存、整合、驗收和寫回與 `claude-print` 共用同一套流程，改了哪些檔案仍由 mah 自己比對。通用部分在 [`mah/proposal.py`](../mah/proposal.py)，目前只接上 `codex-exec`。

結果物件多一個 `edits` 欄位。

```json
{"edits":[{"path":"src/menu.py","replacements":[{"old_text":"limit = 10\n","new_text":"limit = 20\n"}]}]}
```

- `old_text` 在該檔必須剛好出現一次，重疊的出現處也算。每一段都用原文比對，同一檔的片段不能重疊。
- 每個檔案只能列一次，只能改負責的既有檔案。任何一筆不合格就整輪不寫入，原因代號為 `proposal_rejected`，`failure` 會列出第幾筆、哪個檔案、第幾段和理由。
- 模型看到和寫出的換行都是 LF。沒改到的位元組照原檔保留，包含 BOM。新增的行沿用該處的換行方式，檔尾有沒有換行依原檔，片段內照抄的行也保留原換行。刪尾會動到片段外的換行時，整批拒絕，請把相關換行納入原文。
- 檔案須為 UTF-8。空白檔案的 `old_text` 填空字串。
- 提示上限 262,144 位元組，包含任務、引用、可見檔案和固定說明。出卡前檢查，團隊預留整份任務上限。後續輪次先算入已收成果、自測與討論，超限回 16，不建立副本。
- 出卡、核准和派工都核對版本、參與者、任務、快照和讀寫範圍。只有完整的共同開發卡和可核對母卡的團隊輪次能使用提案式 Worker。
- 第二次預檢明確拒絕且未啟動時會退回次數，修好可重送同一輪。放行前發現專案來源已變動也會退回，請重新出卡。執行狀態不明時禁止重送。
- 進度訊息和相同的重複答案不算衝突。兩份不同的完整答案回 `structured_output_conflict`。重複的 `turn.completed` 回 `stream_invalid`，用量未知。兩者都不套用修改。
- 團隊提案沒有留言時填 `"posts": []`。收件仍相容舊版省略欄位的結果。
- 套用前會核對工作副本仍與快照相同，不同就以 `boundary_breach` 結束。寫入途中出錯會還原，原因為 `proposal_apply_failed`。途中程序中斷時沒有結果可收，Run 列為狀態不明，不會重送。
- `codex-exec` 在沒有專案檔案的空資料夾啟動，JSONL 出現任何工具類 item 就立刻停止，以 `boundary_breach` 結束。版本、功能清單、工具宣告、模型快取與登入狀態的檢查和唯讀派工相同，扣除次數前後各做一次。
- Run 資料夾只留提示的雜湊。預檢結果和修改的雜湊寫在 `capture.json`。成功時另存遮蔽、限長的 `edits` 到 `worker-output.json`，隨任務清理。`mah audit <run_id>` 顯示原提案筆數（每檔一筆）和位置。副本只供查閱，驗收仍以實際差異為準。Codex 回報輸入和輸出 token，不回報費用與模型，兩者顯示未知。

接上其他 Adapter 時，在政策啟用 `implements_by_proposal`，在 `registry.WRITE_PROFILES` 登記 `proposal-write-v1`，在 `proposal.RECIPIENTS` 寫明內容送到哪裡，再用 `proposal.snapshot_prompt` 組提示、用 `proposal.apply` 套用回傳的 `edits`。

### 委派實作的失敗原因

寫入派工先看越界、違規工具、逾時和結束碼，再看 Worker 的回傳。`completed`、`partial`、`blocked` 都照常收集、封存和過閘門，後兩種帶著 `worker_report` 標示。判斷集中在 `mah/worker_result.py`，團隊、共同開發和一般委派共用。

| `state_reason` | 說明 |
| --- | --- |
| `result_missing` | Worker 結束了，但沒有交出結構化結果 |
| `result_fields_mismatch` | 缺少必要欄位，或多了不該有的欄位 |
| `result_value_invalid` | 欄位齊全，但內容不合規定，例如摘要太長 |
| `stream_invalid` | 輸出串流有一行讀不懂，已停止執行 |
| `worker_failed` | Worker 自己回報 `failed` |
| `cli_reported_error` | Worker 的 CLI 回報沒有成功。Codex 額度用完時也是這個原因 |
| `proposal_rejected` | 提案式 Worker 的修改有一筆以上不合格，整輪沒有寫入 |
| `proposal_apply_failed` | mah 把修改寫入工作副本時失敗，已還原 |
| `structured_output_conflict` | Codex 的最後訊息與 `-o` 檔不一致 |
| `nonzero_exit` | 結束碼不是 0 |
| `schema_invalid` | 舊紀錄或其他派工方式的格式不符，沒有細分欄位 |

`capture.json` 的 `failure_details` 記錄不符的欄位。`worker-output.json` 是經過遮蔽、有長度上限的 Worker 輸出，雜湊記在 `worker_output_sha256`，只供查閱，不會封存成交付，也不會進入整合、下一輪或報告。只要 CLI 有回報用量和費用，成功或失敗都會記入 `capture.json`。讀不懂的一行仍會立即停止 Worker，只有當時已經寫出的最後結果能提供費用。

### 派工稽核

`mah audit <run_id>` 依時間列出卡片、Grant、Run 狀態與交付事件，每列顯示時間與執行者。加入 `--json` 可取得結構化資料。若擷取紀錄含有越界、拒絕或工具錯誤計數，輸出也會顯示。

稽核以唯讀方式開啟帳本。帳本紀錄的交付有效性、閘門與決定會和本次即時檢查分開顯示。即時檢查比對交付封存與來源，或核對唯讀派工的 `result.json`、`DONE` 與帳本中的結果雜湊。完整性異常只會顯示在輸出中，結束碼仍為 `0`，也不會新增事件或改變狀態。帳本不存在、需要升級，或找不到指定 Run 時，結束碼為 `2`。

### codex-exec

`codex-exec`（[`codex_exec.py`](../mah/adapters/codex_exec.py)）只啟動原生 `codex.exe`，**只支援 Context-Bundle**。`-s read-only` 無法把讀取範圍綁在 Disposable Worktree 內。

- Disposable Worktree 與非唯讀模板一律在預留 Grant 之前以結束碼 17 拒絕。以 `codex-exec` 為目標的一般 `delegate-implement` 卡片在建立時會以結束碼 2 拒絕。共同開發與團隊的實作改走[提案式實作](#提案式實作)，啟動參數與唯讀派工相同。
- 執行期間 JSONL 只要出現 `agent_message`、`reasoning`、`error` 以外的 item（0.154.0 的工具類有 `command_execution`、`file_change`、
  `mcp_tool_call`、`collab_tool_call`、`web_search`、`todo_list`，也包括日後新增的類型），結果一律判為 `FAILED`，原因 `codex_tool_item_observed`，
  不寫出 `result.json` 與 `DONE`；收據的 `observation.tool_items` 記錄實際類型。`error` 是 CLI 的提示（smoke 中為 Code Mode 不可用），不算工具。
- 結構化結果以 `-o` 寫出的 last message 檔為準，並必須與 JSONL 最後一則 agent message 一致；`--output-schema` 由共用的
  `_response_schema` 以程式轉換成嚴格相容版（移除 `minLength` 等關鍵字、`const` 改成單值 `enum`），Verifier 仍以完整模板規則驗收。
- 派工前以空白 `CODEX_HOME` 檢查 `features list`，並用同版 CLI 實際探測頂層 `tools` 和 `input` 裡的 `additional_tools`。只接受空集合或 `functions.exec`、`functions.wait` 這一組，再加上該模型中繼資料宣告、已在下方查證的 EXPLAINED_TOOLS。這兩個 code-mode 宣告可見時，執行端的 `code_mode_host` 與 `disable_in_process_fallback` 必須皆為 `false`。多出任何工具或無法驗證時，以結束碼 17 拒絕。日後若 Codex 提供正式的零工具入口，改用該入口。
- 正式端使用 ChatGPT 登入下的 `CODEX_HOME/models_cache.json`。探測複製這份快取到全新的無憑證 `CODEX_HOME`，並經由 `127.0.0.1` 的 `/models` 提供完全相同的位元組。必須先觀察到 CLI 取得目錄，才接受後續工具宣告。來源、複本、HTTP 回應與模型項目的雜湊寫入 `invocation.json`。探測結果以執行檔、模型、effort、參數與功能狀態、模型中繼資料為鍵存放在 state。啟動前會重新核對，證據不同就拒絕。
- 正式 argv 固定含 `--ignore-user-config`（3b 起），擋住使用者層 `config.toml` 的 `mcp_servers`、`plugins`、`[features]`（rust-v0.169.0 [`config/src/loader/mod.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/config/src/loader/mod.rs#L550-L566) 會把使用者層換成空表）。
  **殘餘風險：** ChatGPT 帳號屬於由管理員管理的工作區（Business、Enterprise、Edu）時，正式執行會以 ChatGPT 身分載入雲端管理設定與 requirements（[`exec/src/lib.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/exec/src/lib.rs#L519-L529)、[`config/src/loader/mod.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/config/src/loader/mod.rs#L213-L230)），探測使用的無憑證 `CODEX_HOME` 拿不到這份設定，所以兩邊的設定來源不同。`--disable` 與 `-c` 蓋不過 requirements。個人訂閱帳號沒有這份雲端設定，不受影響。事後仍有偵測：JSONL 出現工具 item 時結果判為 `FAILED`，但這時工具已經執行過。
- 快取不新鮮（距 `fetched_at` 超過 270 秒）時，prepare 會用正式環境執行一次 `codex debug models`（有網路、不推論）刷新後再讀取；0.169.0 實測會改寫快取。launch 時會重新核對快取：若快取在 prepare 與 launch 之間跨過 270 秒，或有其他 Codex 程序改寫了快取，hash 會改變，派工以結束碼 17 拒絕，Run 取消、Grant 退回，重新派工即可。
- `codex-exec` 與 Codex Desktop 共用同一份 ChatGPT 額度。額度用完時，CLI 在 JSONL 回報 `error` 與 `turn.failed`，Run 以 `FAILED` / `process_failed` 結束，模型沒有推論。
- 不鎖定 CLI 版本：快取的 `client_version` 必須等於實際執行的 `codex --version`。升級後只要功能清單或工具宣告不合格，就以結束碼 17 拒絕。
- 殘餘風險：`debug models` 不接受 `--ignore-user-config`，會讀 `config.toml`；若其中設定了非預設的模型供應商，或 Codex 的正式程序在啟動後自行刷新模型目錄，正式執行看到的目錄可能和探測不同。JSONL 工具項目檢查與工作目錄前後快照仍會執行，涵蓋可觀察的工具事件與檔案變更。
- **模型中繼資料宣告的工具（EXPLAINED_TOOLS）。** `gpt-6.1-sol` 的 `experimental_supported_tools` 含 `send_message_to_user_async`，CLI 會依中繼資料註冊這個工具，`--disable` 關不掉（[`spec_plan.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/tools/spec_plan.rs#L1399-L1407)）。它只在該模型的中繼資料宣告它時才允許出現在探測集合中；Terra 等模型列的是名稱相近的 `send_user_message_async`，不會解鎖它。依 rust-v0.169.0 查證：
  - handler 只產生一則 `AgentMessage` item 並回傳 `{"accepted":true}`，不讀寫檔案、不執行程序、不連網（[`send_message_to_user_async.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/tools/handlers/send_message_to_user_async.rs#L59-L103)）。
  - 每次呼叫送一筆遙測，只含 thread、turn、call ID、工具名稱、時間與狀態，不含訊息內容（[`control_tool_analytics.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/tools/control_tool_analytics.rs#L29-L58)）。
  - 它在 JSONL 中顯示為一般的 `agent_message`，A7 的工具項目檢查看不出它被呼叫過（[`event_processor_with_jsonl_output.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L484-L495)）。內容一樣要經過 `-o` 與 JSONL 一致性檢查、schema 與 Verifier。
  - extension 生命週期 hook：exec 的 in-process app-server 不論功能開關都會註冊 11 個 extension（[`app-server/src/extensions.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/app-server/src/extensions.rs#L52-L142)）。item 完成時只呼叫各 extension 的 `on_item_completed_with_metadata`（[`session/mod.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/session/mod.rs#L3102-L3145)），預設實作什麼都不做（[`contributors.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/ext/extension-api/src/contributors.rs#L249-L270)）。唯一覆寫它的是 goal extension：只在有 state DB 時註冊，且只在 Goals 功能開啟時動作，而 `goals` 在固定 disable 清單裡；即使開啟，也只更新記憶體中的回合統計（[`goal/extension.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/ext/goal/src/extension.rs#L297-L312)、[`goal/accounting.rs`](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/ext/goal/src/accounting.rs#L175-L215)）。

  2026-11-15 的 Sol smoke（[CODEX_SMOKE_TEST.md](v2/CODEX_SMOKE_TEST.md)）派工當下，帳號回傳的 `gpt-6.1-sol` 中繼資料沒有宣告 `send_message_to_user_async`，B1 只擷取到 `functions.exec`、`functions.wait`，所以這個工具沒有在真實派工中驗證到。同一個模型的中繼資料在相隔數十秒的兩次抓取之間曾經不同，因此每次派工都要重新探測。2026-11-19 起 Skill 的 GPT 預設建議改為 `gpt-6.2-sol`（見下方探測表說明）。舊版真實派工收據仍可查核。
- **探測表**（`codex-cli 0.169.0`，2026-11-15，6.2 為 2026-11-19，本機替身，不推論；每次派工前都會重新探測，這張表只是當時的紀錄）。
  所有模型的 `tool_mode` 都是 `code_mode_only`。B2 在每一列都相同：disable 78 項，仍開啟的只有 `secret_auth_storage`、`unified_exec`（`shell_tool` 為 `false`），以及 7 個 `removed` 階段的已說明功能。帳號另有兩個隱藏模型，不列在表中。

  | 模型 | effort | 擷取到的工具集合 | 結果 |
  | --- | --- | --- | --- |
  | `gpt-6.2-sol` | low、medium、high、xhigh（2026-11-19） | `functions.exec`、`functions.wait`、`functions.send_message_to_user_async` | 通過（中繼資料宣告了 `send_message_to_user_async`） |
  | `gpt-6.2-astra` | low、medium、high、xhigh（2026-11-19） | `functions.exec`、`functions.wait`、`functions.send_message_to_user_async` | 通過（中繼資料宣告了 `send_message_to_user_async`） |
  | `gpt-6.1-sol` | low、high | `functions.exec`、`functions.wait`、`functions.send_message_to_user_async` | 通過（中繼資料宣告了 `send_message_to_user_async`） |
  | `gpt-6.1-terra` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-6-astra` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-6-sol` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-6-luna` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-5.6-sol` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-5.6-terra` | low、high | `functions.exec`、`functions.wait` | 通過 |
  | `gpt-5.6-luna` | low、high | `functions.exec`、`functions.wait` | 通過 |

  6.2 兩個模型於 2026-11-19 以同一流程補測（B2 同樣是 disable 78 項），中繼資料的 `supported_reasoning_levels` 都列出 low～xhigh。帳號沒有 6.2 Terra。

  **GPT 預設建議（2026-11-19 起）是 `gpt-6.2-sol`**，`gpt-6.1-terra` 改為可指定（selectable，不是 refused，手打覆寫 `terra` 仍可用）。依據是帳本的真實派工：`gpt-6.2-sol` 2/2 `SUCCEEDED`／`ACCEPTED`（low、medium）；`gpt-6.1-terra` 0/1，medium 的 Context-Bundle Review 在 `turn.started` 之後沒有任何事件，900 秒逾時。同一個 Bundle 隨後改用 `gpt-6.2-sol · medium` 重送，75 秒完成並驗收通過。

  在加入 EXPLAINED_TOOLS 之前，`gpt-6.1-sol` 兩種 effort 都以「functions 底下出現未預期的 `send_message_to_user_async`」被拒絕。6.x 的其他模型在中繼資料列的是 `send_user_message_async` 和 `clock`，0.169.0 沒有註冊這兩個工具；日後版本若註冊，B1 會拒絕。
- **帳本的 `model_observed` 為空是預期行為。** agy 與 codex 的 CLI 不回報實際使用的模型，收據的 `model_observed` 為 `"unknown"`，帳本欄位維持 null；只有 `claude-print` 會有值（取自 `modelUsage`）。
- 出卡前檢查（`mah preflight`）也會經由 `codex app-server` 的 `account/rateLimits/read` 唯讀查詢 ChatGPT 額度（不推論）。只有明確查到 `ordinaryUsageAllowed` 為 `false` 時，出卡前檢查才以「ChatGPT 額度已用完，重設時間 <本地時間>」擋下；查詢失敗、逾時或格式無法解讀時不擋，Doctor 會顯示結果。程式只送出 `initialize`、`initialized` 和這個查詢，不使用額度重設券。
- 殘餘風險：`CODEX_HOME` 的全域 `AGENTS.md`（及 `AGENTS.override.md`）會注入 Worker，目前沒有可關閉的設定；`project_doc_max_bytes=0` 只擋專案層級的指示。
  這些指示可能影響回答內容，輸出仍受 schema 與 Verifier 約束。Doctor 偵測到非空的全域指示時會以「需人工驗證」提示。

## 4. 選用能力：收據完整性檢查

若 Adapter 會封存可獨立核對的程序收據，可註冊 `check(run_directory, run_summary, result_sha256) -> bool`，並以 `capture_reason` 提供原因字串。Verifier 在結果已完成時呼叫它；回傳 `False` 時驗收維持 `pending`，原因為該 Adapter 註冊的字串（`agy-print` 為 `agy_capture_integrity`，`claude-print` 為 `claude_capture_integrity`；沒提供時為 `capture_integrity`）。沒有註冊檢查時 Verifier 直接略過。繼承 `CliWorkerAdapter` 的 Adapter 可直接註冊它的 `capture_matches`。

## 5. API 類 Adapter 的限制

透過 HTTP API 呼叫模型的 Adapter（例如 OpenAI 相容 API）無法讓模型唯讀查閱工作樹，因此只能使用 **Context-Bundle**，`prepare_invocation` 必須拒絕 Disposable Worktree。

## 6. 必要測試

在 `tests/v2/` 新增測試，至少涵蓋：

- 實例通過 `isinstance(adapter, Adapter)`。
- 政策旗標與預期行為一致（核准來源、範圍綁定、Verifier 驗收等）。
- 經由 `RunManager.dispatch` 完成一次離線派工：建立卡片、核准、派工、Verifier 驗收、採納。可參考 `tests/v2/test_adapter_registry.py` 的 `DummyAdapter`。
- 中斷與復原：`collect_saved` 不會重新啟動 Worker。
- 不得在測試中呼叫真實模型；以替身取代外部程序或網路請求。

## 7. 合併前的真實派工驗收

離線測試通過後，合併前必須完成**至少一次真實派工驗收**：以真實 Worker 完成卡片、核准、派工、主控獨立查核、`verify` 與 `accept`／`reject-result`，並在 README 的「Worker 驗收狀態」照實記錄驗收範圍。尚未驗收的部分必須標明。

## 8. 後續

- **agy 搬到共用基底（已完成）。** `AgyPrintAdapter` 已繼承 `CliWorkerAdapter`，重複的程序核心已刪除；`tests/v2/test_agy_golden.py` 的黃金 Run 目錄鎖定搬移前後的位元組。
- **退款證據通用化（已完成）。** 帳本退款判斷同時接受 `capture_sha256` 與 `agy_capture_sha256`。`claude-print` 目前仍未開啟 `refunds_unstarted_process`，開啟需要另外決定。
- **帳本欄位（已完成）。** `RunManager.claim_launch` 在發布 `invocation.json` 的同一個交易內，把它的 `cli_version` 寫進 `runs.cli_version`；收集時把收據 `observation` 的 `model_observed`、`effort_observed` 寫進同名欄位。兩者都只寫一次（`COALESCE`），值為 `"unknown"` 時維持 null（agy 一律回報 unknown，所以 agy 的這兩欄是 null）。已結束的舊 Run 不回填，收據位元組不變。
- **`.pending` 串流刻意保留。** `<prefix>.stdout.pending`、`<prefix>.stderr.pending` 是 `<prefix>.process.json` 雜湊所指的原始封存來源，`collect_saved` 每次都讀它們來核對，所以收集後不刪除；與 `<prefix>.stdout.json`、`<prefix>.stderr.txt` 位元組相同，佔用通常只有數 KB。日後由清理指令連同整個 Run 目錄一起刪除。

### 開源前修補階段延後的待辦

- **清理指令（已完成）。** `mah cleanup`（[`mah/cleanup.py`](../mah/cleanup.py)）預設只列出，`--apply` 才刪除已結束 Run 的目錄與經過驗證的 Disposable Worktree，天數取自 `privacy.retain_run_dirs_days`（0 代表停用 `--apply`）。團隊與單一 Worker 的共同開發按任務清理，詳見 README 的「舊資料清理」。隔離自測的暫存副本有獨立鎖，異常中斷後可於下次自測、收件或套用清理時回收。帶回的自測輸出會遮蔽這次的暫存路徑與家目錄，降低意外揭露風險，無法防止刻意編碼。引用的匯入原文另用 `mah import cleanup` 清理，須符合原有條件且距所有引用任務結束的最後相關事件嚴格超過 30 天。仍待核准的卡片只保護到建卡後第 30 天（含）。
- **卡片綁定快照 HEAD（已完成）。** 卡片可以帶選填欄位 `snapshot_head`（40 或 64 位小寫十六進位，格式錯誤時出卡以結束碼 2 拒絕）。核准時併入 Grant 範圍；`RunManager.claim_launch` 在轉 `LAUNCHING` 之前比對 Disposable Worktree 的 HEAD，不符或用在 Context-Bundle 時以結束碼 10 拒絕，Run 仍在 `PREPARED`，由 `dispatch` 取消並退回額度，Worker 不會啟動。卡片和 Grant 只有一方帶這個鍵時也以 10 拒絕。舊卡與舊 Grant 兩邊都沒有這個鍵，內容雜湊與比對結果不變。
- **收據雜湊鏈沒有金鑰。** 屬於同一 Windows 帳號下的已知限制，見 [DISCLAIMER.md](../DISCLAIMER.md)。
