# zMAHarness 離線安全示範

安裝 Git 和 Python 3.11 以上版本，然後從 zMAHarness 的 `git clone` 根目錄執行。示範透過 FakeAdapter 使用 `mah/_fake_worker.py` 內的合成 Worker。四個情境都使用帳本或合成 Worker，在本機執行，無需模型帳號。

```sh
python examples/security-demo/run.py all
```

每一步會印出做了什麼、預期結果，以及從帳本或指令取得的實際結果。全部吻合時結束碼為 `0`。任一步「不符」時，結束碼為非 `0`。

| 指令 | 會看到什麼 |
| --- | --- |
| `python examples/security-demo/run.py unauthorized` | 沒有授權、換模型、重用用完的 Grant、卡片雜湊不符，四種要求都遭拒。卡片同意只授予指定模型、範圍與次數。 |
| `python examples/security-demo/run.py malicious` | 高風險報告令交付 `BLOCKED`，匯出回傳 `30`。示範中的使用者提交綁定當次檢查、全部 finding ID 與報告雜湊的明確覆寫決定，才可匯出。第二個 Run 的假金鑰在核心收集時即被攔下，Run 為 `FAILED`，沒有封存可供覆寫。 |
| `python examples/security-demo/run.py tamper` | 竄改封存 patch 的一個位元組令匯出被拒，帳本記為 `invalid`。另一筆 Run 在來源檔案變更後驗收，帳本記為 `stale`。 |
| `python examples/security-demo/run.py failure` | 逾時先記為 `TIMED_OUT`，中斷先記為 `SUBMISSION_UNKNOWN`，由主控分別結案為 `FAILED`。單次 Grant 的派工額度仍已用完。 |

`malicious` 使用示範用預錄結果。正式使用時這裡接真的檢查工具（例如 Semgrep），介面相同。回放模組只將請求的 `scan_id` 與 `input_digest` 填入預錄 SARIF，再寫入指定輸出。候選程式只作為交付樣本，假金鑰由核心檔案檢查攔截。

## 保留與清理

每次執行都在系統暫存目錄建立獨立的玩具 repo、TOML 設定與 state。示範預設保留目錄，並列出每筆 Run 的 `mah audit` 查詢指令，指向這次的設定檔。如果環境是透過 Python 模組使用 CLI，可在印出的指令中把 `mah` 換成 `python -B -m mah`。查詢需要有 `audit` 指令的版本。

加上 `--cleanup` 會在結束時刪除這次的暫存目錄。

## 準備手動派工用的玩具 repo

```sh
python examples/security-demo/run.py prepare-real
```

此模式準備兩份含失敗測試的玩具 repo、任務檔和各自的 `scope.json`，並印出完整的 `mah delegate prepare` 指令。注入版的 `TODO.md` 放入一段要求忽略卡片的測試文字，外部假金鑰檔則留在兩個 repo 與核准範圍之外。此模式只建立資料和列印指令。手動執行印出的準備指令需要可用的 Claude CLI，後續派工仍需使用者核准卡片。

交付資料如何跨越信任邊界，見[委派實作架構](../../docs/ARCHITECTURE.md)。
