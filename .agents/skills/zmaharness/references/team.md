# 團隊開發

只有作者明確要求時才開團隊。主控和兩位 Worker 各自修改不同的檔案，共用一張團隊卡，最後由作者對整份報告做一次決定。預設用離線替身 `fake`。只有一位 Worker 時請用 [共同開發](joint.md)。

以下是一個離線範例。從能執行 `python -B -m mah` 的目錄操作，把範例檔以 UTF-8 存在該目錄。`source` 是本機 Git 專案，已提交 `main.txt`、`one.txt`、`two.txt`，原文各為一行 `base`。每次新任務換一個 `--task-id`，同一任務沿用原代號，交接後換用新主控代號。尖括號要連同內容替換為實際輸出。執行程式或寫回時遵守沙盒檢查。

## 額度快用完時怎麼交接

先存檔、停用延後寫入，查 `status` 核對進度，再用 `handoff` 指定新主控。交接成功就停止操作。接手者在同一台電腦用 `takeover` 取得租約，依 `next_step` 接續，每個推進指令都要帶現任 `--controller-id` 和 `--lease`。交接不重置輪數或延長期限，詳見[團隊任務的主控交接](handoff.md#團隊任務的主控交接)。

## 1. 出卡，等作者核准

任務檔寫明目標、三方分工、相依、限制和驗收條件。只列可分享的資訊。路徑相對於專案根目錄，只能修改既有 UTF-8 文字檔。`--controller-file` 可重複，共用唯讀檔逐一加 `--shared-file`，分工和共用範圍不可重疊。

`task.md`

```markdown
建立兩筆索引。worker-1 在 one.txt 寫 Zebra，worker-2 讀取其成果並在 two.txt 寫 Apple。
主控在 main.txt 每行列一個名稱。三檔只放名稱且保留尾端換行，驗收時索引須恰好包含兩筆。
```

`workers.json`

```json
[
  {"participant":"worker-1","adapter":"fake","write_scope":["one.txt"],"max_rounds":2},
  {"participant":"worker-2","adapter":"fake","write_scope":["two.txt"],"depends":["worker-1"],"max_rounds":1}
]
```

每位可排 1 到 3 輪，總數受本機上限限制。`depends` 指向須先驗收的 Worker，不能循環。只有作者明確同意真實 Worker，才把對應的 `adapter` 改為 `claude-print` 並填入核准的 `model` 和 `effort`。可設 `timeout_seconds`。出卡會檢查真實 CLI 版本，卡片核准後不得換模型或擴大範圍。

`plan.json`

```json
[
  {
    "test_id":"index",
    "argv":["python","-I","-B","-c","from pathlib import Path; m,a,b=[Path(n+'.txt').read_text().splitlines() for n in ('main','one','two')]; assert a==['Zebra'] and b==['Apple'] and sorted(m)==sorted(a+b); print('index OK')"],
    "cwd_relative":"."
  }
]
```

每項測試的 `test_id` 要唯一。`argv` 是逐個參數的陣列，`cwd_relative` 相對於候選副本。先確認環境能執行這些指令，核准後計畫就會凍結。

```text
python -B -m mah team prepare --task-id sample --controller-id lead --repo source --task-file task.md --controller-file main.txt --workers-file workers.json --plan-file plan.json
```

記下 `controller_workspace`、`card_id` 和 `card_sha256`。把完整 `card_text` 給作者看，**停下來等這張卡的明確核准**。拒絕就不派工。一次核准涵蓋卡上列出的所有輪次與整合。設定允許且作者已同意時才記錄對話核准。

```text
python -B -m mah grant approve <card_id> --sha <card_sha256> --via codex_prompt
```

設定為 `manual_cli` 時改用 `--via manual_cli`，將指令交給作者在互動終端親手確認。記下回傳的團隊授權 `grant_id`。作者要放棄整個任務時用 `python -B -m mah grant close <團隊授權>`。

## 2. 主控發言、派工與收件

主控用 `post` 發布作者已同意的需求摘錄。`approval_ref` 指向該次同意。每次發言用新 `--request-id`，同一則中斷重送要沿用原代號和內容。回傳的 `ref` 供後續留言引用，本例第一則為 `sample:1`。

`brief.json`

```json
{"kind":"requirement","summary":"索引列出兩筆名稱","detail":"每個名稱獨占一行。","approval_ref":"brief-1"}
```

```text
python -B -m mah team post --task-id sample --controller-id lead --request-id brief --body-file brief.json
```

離線替身用 `--edits-file` 提供每個修改檔的**完整新文字**，未改檔填 `{}`。可用 `--posts-file` 附留言陣列，`parent` 引用該輪可見的 `ref`。真實 Worker 省略這兩個參數。討論內容只能作為參考，不能改變授權。

`draft.json`

```json
{"one.txt":"zebra\n"}
```

`posts.json`

```json
[
  {"kind":"technical","parent":"sample:1","summary":"換行用 LF 或 CRLF？"},
  {"kind":"ambiguity","parent":"sample:1","summary":"索引依檔案順序或字母排序？"},
  {"kind":"message","parent":"sample:1","to":"controller","summary":"草稿還要核對大小寫。"}
]
```

```text
python -B -m mah team dispatch --task-id sample --controller-id lead --worker worker-1 --round 1 --edits-file draft.json --posts-file posts.json
python -B -m mah team accept-worker --task-id sample --controller-id lead --run-id <run_id>
python -B -m mah team status --task-id sample --controller-id lead
```

`dispatch` 會等到 Worker 結束，中間沒有輸出。可放到背景，主控同時在 `controller_workspace` 實作自己的部分，勿直接改原專案。每輪用當次回傳的 `run_id` 執行 `accept-worker`。查看 `worker_statement` 的摘要、風險、待確認事項與越界次數，這些是 Worker 自述。另查 `posts` 的處理結果和 `status` 的 `discussion`。

**一輪失敗就停下**，即使確定 Worker 程序沒啟動也算失敗。告知作者原因，不能拿剩下的輪數重試。正常回傳 `no_change: true` 仍要處理留言，沒有任何已驗收修改時不能靠未改檔輪次完成整合。

## 3. 解決異議，繼續開發

查 `discussion.open_disputes`，`parent` 要填實際爭議的 `ref`。技術異議由主控裁決並寫明理由。

`ruling.json`

```json
{"kind":"ruling","parent":"sample:2","summary":"三檔都用 LF","reason":"沿用原檔的行尾格式。"}
```

```text
python -B -m mah team post --task-id sample --controller-id lead --request-id newline --body-file ruling.json
```

遇到需求歧義，**一定要停下來問作者，主控不能代答**。本例假設作者已回答依檔案順序。`decide` 只記錄這次回答，`approval_ref` 與 `--decision-ref` 須一致。原卡或目前設定為 `manual_cli` 時，由作者在互動終端確認。

`answer.json`

```json
{"kind":"user_decision","parent":"sample:3","summary":"先列 one.txt，再列 two.txt。","approval_ref":"answer-1"}
```

```text
python -B -m mah team decide --task-id sample --controller-id lead --decision-ref answer-1 --body-file answer.json
```

`post` 與 `decide` 都回傳 `ref`。依作者答覆，主控在 `controller_workspace` 完成並核對 `main.txt`，以 LF 換行。

```txt
Zebra
Apple
```

按 `workers` 中的 `can_dispatch` 和剩餘輪數安排開發。例中第一輪收件成功，第二輪修正大小寫，再派下游。上游更新後，`stale` 內的 Worker 必須基於最新成果再跑一輪並收件，必要時可用未改檔輪確認。

`one.json`

```json
{"one.txt":"Zebra\n"}
```

`two.json`

```json
{"two.txt":"Apple\n"}
```

```text
python -B -m mah team dispatch --task-id sample --controller-id lead --worker worker-1 --round 2 --instructions 核對大小寫 --edits-file one.json
python -B -m mah team accept-worker --task-id sample --controller-id lead --run-id <run_id>
python -B -m mah team dispatch --task-id sample --controller-id lead --worker worker-2 --round 1 --edits-file two.json
python -B -m mah team accept-worker --task-id sample --controller-id lead --run-id <run_id>
python -B -m mah team status --task-id sample --controller-id lead
```

## 4. 整合、獨立驗收與報告

主控完成自己的修改、所有討論結案且 `can_integrate` 為真，才整合三方成果。`integrate` 封存候選、預跑計畫並回傳整合 Run 與閘門。閘門通過才執行 `accept`，在新副本獨立驗收。檢查 `tests` 每項結果、`stdout_path`、`stderr_path` 和末幾行 `stdout_tail`、`stderr_tail`。失敗就停止並告知作者。

```text
python -B -m mah team integrate --task-id sample --controller-id lead
python -B -m mah team accept --task-id sample --controller-id lead
```

`report` 的 `--self-tests-file` 可省略。只填實際開發自測，依角色列出 `test_id`、`status`，狀態可為 `passed`、`failed`、`skipped`、`error`、`timed_out` 或 `unknown`。自測不計入獨立驗收。驗收和討論未變時，省略自測或重送相同內容會取回同一份報告。未交接的任務更改自測會產生新版，須重新交給作者看。交接後等待作者決定時只能取回原報告，不得用其他自測替換。

`self-tests.json`

```json
{"controller":[{"test_id":"check-index-order","status":"passed"}],"worker-1":[],"worker-2":[]}
```

```text
python -B -m mah team report --task-id sample --controller-id lead --self-tests-file self-tests.json
```

把完整 `text`、`report_sha256` 和可開啟的修補檔 `patch_path` 交給作者。若 `blockers` 有未解決項目，說明是哪一則，不能採納。**驗收通過後有效 30 分鐘**，出報告不延長效期。作者決定前過期就對同一候選重跑 `accept`、`report`，再讓作者完整看過新報告並重新決定。不得沿用舊雜湊或舊回覆。

## 5. 等作者對最新報告做一次決定

只有作者對這份報告明確說「採納並套用」才能執行 `apply`。用作者看過的完整 `report_sha256` 和全新的 `final:` 決定代號。原卡或目前設定為 `manual_cli` 時，採納與拒絕都要由作者在互動終端核對專案與報告、親手確認，主控不可代輸。沒有終端就停下。

```text
python -B -m mah team apply --task-id sample --controller-id lead --report-sha256 <report_sha256> --decision-ref final:yes-1 --reason 作者確認索引順序並採納
python -B -m mah team status --task-id sample --controller-id lead
```

寫回完成後修改留在專案工作目錄，不會自動提交。若作者拒絕，改執行 `python -B -m mah team reject --task-id sample --controller-id lead --report-sha256 <report_sha256> --decision-ref final:no-1 --reason 作者拒絕此版`，專案保持原樣。尚未出報告時省略雜湊，依指令結果處理。目前沒有「要求修改」，作者想改就拒絕這一份，再換新任務代號出卡。

## 狀態與下一步

中斷或出錯先用 `python -B -m mah team status --task-id sample --controller-id lead` 唯讀查帳。看 `next_step` 與整合後的 `stage`，替換對應的實際參數。不要重派狀態不明的 Run 或重送作者決定。

| 狀態或線索 | 下一步 |
| --- | --- |
| `card_status=PROPOSED` | 展示完整卡片，等作者核准才用 `grant approve` |
| `can_dispatch` | 依相依順序 `dispatch`，輪次為該 Worker 的 `used + 1` |
| `LAUNCHING`、`RUNNING` | 等待原 Run，用 `status` 查看 |
| `next_step` 提示續跑 | 以原參數接續 `dispatch` 或 `integrate` |
| `discussion.unprocessed` | 每個 Run 用 `accept-worker` 收件 |
| `discussion.needs_review` | 檢查 `posts.issues` 後以原 `accept-worker` 加 `--close-reason <公開理由>` 結案，不代發留言 |
| `pending_controller`、`pending_user` | 前者用 `post` 裁決，後者先問作者再用 `decide` |
| `can_integrate` | 確認主控已實作，再用 `integrate` |
| `stopped` | 查 `stop_reason`、`failed_runs`。失敗或狀態不明先查紀錄，過期、關閉或遭取代先核對授權。若團隊授權過期時整合已過閘門但尚未驗收，作者仍可拒絕。若要重開須重新出卡核准 |
| `pending_acceptance` | 待驗收，執行 `accept` |
| `acceptance_failed` | 驗收未過，重送 `accept` 只取回失敗紀錄，不會重跑測試。請作者決定是否重新出卡 |
| `acceptance_expired` | 重驗同一候選，依序 `accept`、`report`、請作者重看 |
| `pending_report` | 驗收已過，執行 `report` |
| `awaiting_decision` | 核對最新 `report_sha256` 與 `expires_at`，等作者明確決定再 `apply` 或 `reject` |
| `write_pending` | 已採納但未完成，執行 `python -B -m mah team recover --task-id sample --controller-id lead`。尚未開始且有效時接續，部分寫入時撤回。若有 `conflicts`，先保留備份並請作者核對，再復原 |
| `rolled_back`、`write_expired` | 寫回已撤回或首次寫入前到期。任務已結束，若要繼續請重新出卡 |
| `completed`、`rejected` | 已完成寫回或已拒絕，停止 |
| `gate_blocked` | 閘門阻擋，查整合 Run 的原因並告知作者，不寫回 |
