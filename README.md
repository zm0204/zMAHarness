English | [README.en.md](README.en.md)

# zMAHarness Skill

讓你正在用的 AI 找別的模型幫忙，也能在做到一半時換另一個 AI 接手。派工要你同意，改好的內容也由你決定要不要採納。

zMAHarness Skill 裝在你平常用的 AI 裡，另外附一個本機 CLI 工具，可以搭配 Codex、Claude Code 和 Antigravity 使用。你正在用的 AI 是主控，平常自己把工作做完。找別的模型有幫助時，它才出示卡片問你。

## 可以做什麼

| 你想做的事 | 用哪個功能 |
| --- | --- |
| 請別的模型看一遍、找問題，或給第二意見 | 唯讀審查與研究，只讀不改 |
| 把一部分工作交給別的模型寫 | 委派實作，或和 1～2 位 Worker 一起開發 |
| 額度用完或想換 AI，讓下一個接著做 | 接力 |

## 派工

1. **提議**　主控判斷有幫助時，出示一張卡片，寫明派給哪個模型、可以讀寫哪些檔案。你也可以主動要求。
2. **同意**　你同意才派工。不同意就由主控自己繼續，同一個問題不再追問。
3. **採納**　Worker 寫程式時只在獨立的副本裡改。主控獨立驗收後給你報告，你說「採納並套用」才寫回專案，說「拒絕」就什麼都不改。

小工作通常由主控自己做就好，什麼時候值得分工見[不同的協作方式](#不同的協作方式)。

## 接力

一個 AI 自己做的工作，做到一半可以換另一個 AI 接著做。換手在你的電腦上進行，不呼叫模型，也不連網。

1. **開始**　把工作交給第一個 AI 時說「用接力做這件事」。它在獨立的工作副本裡做，每做完一段就記下測試結果。
2. **接手**　它停掉時，打開另一個 AI 說「接手」。新的 AI 執行一行指令，就看得到目標、改了哪些檔案、最後測試結果和下一步。前一個 AI 不用做任何事，工作可以一直換手下去。
3. **採納**　做完後先獨立驗收，再給你一個畫面看得完的報告，一樣由你決定要不要寫回。

### 接力怎麼保護專案

- **採納前專案不變**　所有修改都在工作副本裡。寫回前會再逐一確認檔案，有變動就停下，不覆寫。
- **換手後只有一位有效**　前一個 AI 的接力指令會被擋下。它再改自己的舊副本，也不會影響新的副本。
- **你可以繼續改專案**　接力會停下並列出你改了什麼。你說要繼續，AI 就從專案現在的內容接著做。兩邊改到同一個檔案時不會自動合併，少了你的修改會列出來問你。
- **寫回中斷可以復原**　只撤回這次寫入而且沒被改過的檔案。你後來改過的檔案不會動，由你決定怎麼結束，原始內容的備份會留著。
- **不該寫回的會擋下**　範圍外的修改、連結、私人檔案和疑似密碼都不能寫回，會指出是哪個檔案。

目前的限制：只能在同一台電腦上換手，不支援刪除和改名，被 `.gitignore` 排除的新檔案不能寫回。接力擋得住舊的 AI 執行接力指令，但擋不住它直接去改專案檔案，遇到時會在寫回前停下。

完整步驟見[接力指南](.agents/skills/zmaharness/references/relay.md)。

想先試試看，安裝後照[第一個離線範例](#第一個離線範例)貼兩段指令就好。名詞、上限和驗收狀態見[操作規格、上限與驗收紀錄](docs/OPERATIONS_AND_LIMITS.md)。

## 第一次使用

### 1. 需要什麼

- **必要（含離線試跑）**：Windows 11、Git、PowerShell 5.1 或 7、Python 3.11 以上（`python.exe` 加入 PATH，並啟用使用者套件目錄）。離線試跑**不需要**任何模型帳號、外部 CLI 或 Docker。
- **主控介面（日常協作用）**：[Codex Desktop](https://openai.com/codex/)、[Claude Code](https://code.claude.com/docs/) 或 [Antigravity](https://antigravity.google/)。
- **選用真實 Worker CLI**：Gemini（`agy`）、Claude（`claude`）、GPT（`codex`）或本機 API；安裝與登入安全邊界見 [Worker 環境細節](docs/OPERATIONS_AND_LIMITS.md#worker-環境細節與驗收狀態)。
- **選用 Docker Desktop**：只有團隊開發使用 `dev_tests` 隔離自測時才需要；不用自測就不需要 Docker。

若需要安裝 Python，可在一般 PowerShell 執行 `winget install -e --id Python.Python.3.13`（或從 python.org 安裝並勾選 **Add python.exe to PATH**）。如果 `python.exe` 指向 `Microsoft\WindowsApps` 假捷徑，請到「設定 → 應用程式 → 進階應用程式設定 → 應用程式執行別名」關閉 `python.exe` 和 `python3.exe`，重開終端機再安裝。

### 2. 安裝與建立設定檔

**標準安裝（建議）**：在一般 PowerShell 終端機（勿在 AI Agent 受限沙盒內）執行：

```powershell
git clone https://github.com/zm0204/zMAHarness.git
Set-Location zMAHarness
.\setup.ps1
```

`setup.ps1` 會以一般使用者權限完成三件事：
1. 在 Python 使用者套件目錄寫入 `zmaharness.pth`，讓你在任意專案都能執行 `python -B -m mah`。
2. 從範本 [`harness.local.example.toml`](harness.local.example.toml) 建立本機設定 `%LOCALAPPDATA%\zMAHarness\harness.local.toml`（預設啟用 `["codex-exec", "gui-terra", "agy-print", "claude-print"]` 與對話核准 `codex_prompt`；已有設定檔時原樣保留）。
3. 同步安裝 Skill（含 `references/`）到三處：
   - `%USERPROFILE%\.agents\skills\zmaharness\`
   - `%USERPROFILE%\.claude\skills\zmaharness\`
   - `%USERPROFILE%\.gemini\config\skills\zmaharness\`

**不跑 `setup.ps1` 的手動／獨立測試設定**：若想完全隔離於獨立資料夾（必須在任何 Git 專案與雲端同步目錄之外），複製範本 [`harness.local.example.toml`](harness.local.example.toml) 並設定 `ZMAHARNESS_HOME`：

```powershell
New-Item -ItemType Directory -Force 'C:\temp\mah-home' | Out-Null
Copy-Item -LiteralPath '.\harness.local.example.toml' -Destination 'C:\temp\mah-home\harness.local.toml'
$env:ZMAHARNESS_HOME = 'C:\temp\mah-home'
$env:PYTHONPATH = (Get-Location).Path
```

> 若機器上已有另一份 `zmaharness.pth`，手動測試時改用 `python -s -B -m mah ...` 避開使用者套件目錄，避免載到別份副本。

### 3. 確認裝好與載入的副本

```powershell
# 確認目前載入的是哪一份程式副本與設定檔（純離線、唯讀）
python -B -m mah where

# 純離線檢查環境、設定檔與三處 Skill（不查額度、不寫快取）
.\doctor.ps1 -Offline
```

- `python -B -m mah where` 會列出實際載入的 `repo_root`、`package_path`、`config_path` 與 `example_config_path`；若與 `zmaharness.pth` 註冊的副本不同，會顯示 `copy_mismatch: true` 與提醒。
- `.\doctor.ps1 -Offline` 只做本機離線檢查，不呼叫外部 CLI 查額度，也不寫入 `state\routing_cache.json`。不加 `-Offline` 時會額外查詢 CLI 登入／額度與帳號模型目錄並寫入快取。
- 只有 `[失敗]` 會讓結束碼變為 1；`[需人工驗證]` 與 V1 段落的 `[未使用]` 不算失敗。

### 第一個離線範例

這個範例走完一次接力，不需要任何模型帳號，也不連網，大約 1 分鐘。所有檔案都是範例自己建立的，放在 `C:\temp` 底下的新資料夾。派工的流程另有[共同開發的離線範例](#共同開發的離線範例)。先整段貼上：

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$id = Get-Date -Format 'MMddHHmmss'
mkdir "C:\temp\relay-$id\demo\src", "C:\temp\relay-$id\demo\checks" | Out-Null; Set-Location "C:\temp\relay-$id"
'VALUE = 1' | Set-Content demo\src\app.py -Encoding ascii
'import sys; sys.exit("VALUE = 2" not in open("src/app.py").read())' | Set-Content demo\checks\check.py -Encoding ascii
git -C demo init -q; git -C demo add .; git -C demo -c user.name=demo -c user.email=demo@example.com commit -qm init
'Change VALUE to 2' | Set-Content task.md -Encoding ascii
'[{"test_id": "value", "argv": ["python", "-B", "checks/check.py"]}]' | Set-Content plan.json -Encoding ascii

# 第一個 AI 開始，在工作副本改到一半就停掉
$a = python -B -m mah relay start --task-id "relay-$id" --repo demo --task-file task.md --plan-file plan.json --dir src --controller claude | ConvertFrom-Json
'VALUE = 2' | Set-Content "$($a.workspace)\src\app.py" -Encoding ascii

# 第二個 AI 接手，看得到目標和已經改了什麼
$b = python -B -m mah relay takeover --task-id "relay-$id" --from-turn 1 --controller codex | ConvertFrom-Json
"目標　$($b.goal)"; "已經改了　$($b.changes.items.path)"; "下一步　$($b.message)"

# 獨立驗收，再出報告
python -B -m mah relay verify --task-id "relay-$id" --lease $b.lease | Out-Null
$r = python -B -m mah relay report --task-id "relay-$id" --lease $b.lease | ConvertFrom-Json
$r.text; "專案現在還是　$(Get-Content demo\src\app.py)"
```

畫面上會出現報告，而專案還是原本的內容。看過報告，決定採納才貼這一段：

```powershell
Invoke-Expression $r.decision_steps.apply | Out-Null
"寫回後變成　$(Get-Content demo\src\app.py)"
```

實際使用時不用自己打這些指令。跟 AI 說「用接力做這件事」和「接手」，它會照[接力指南](.agents/skills/zmaharness/references/relay.md)執行，並把報告給你看。

## 日常流程

### 在任意專案協作

安裝後，用選定的主控開啟目標 Git 專案。在 Codex Desktop 輸入 `$zmaharness`、在 Claude Code 輸入 `/zmaharness`，或直接交辦開發工作；符合 T1～T5 觸發條件時，主控會先執行一次唯讀的 `python -B -m mah route`（檢查 Git 專案、本機設定、Worker 登入與額度並選模），再於對話顯示 **【zMAHarness 協作建議】** 卡片。

- **不同意**：主控立即自行繼續原任務，同一問題不再追問。
- **繼續協作**：選擇建議模型、備選模型，或手打覆寫模型／effort／範圍。主控完成派工後會獨立查核並決定是否採納。

| 審查模式 | 適用情況 |
| --- | --- |
| **Context-Bundle** | 1～2 個核心檔案能完整封裝在預設 32 KB 的任務上限內，可審查未提交的完整檔案。 |
| **Disposable Worktree** | 跨檔、大檔或需要追查關聯檔案。快照自動排除專案 AI 設定檔（`.claude/`、`AGENTS.md` 等，見 [詳細規則](docs/OPERATIONS_AND_LIMITS.md#路徑沙盒與進階設定)）。 |

### 同意的信任模型

- **對話核准（`codex_prompt`，預設）**：作者在對話中同意後，由主控執行 `python -B -m mah grant approve --via codex_prompt` 記錄核准。此紀錄由主控寫入，CLI 驗證卡片雜湊、範圍與次數，但無法阻止不遵守 Skill 的主控自行寫入。
- **終端機核准（`manual_cli`）**：需要硬性保證時，在本機 TOML 設 `approval.mode = "manual_cli"`，之後每張卡（及共同開發／團隊最終採納拒絕）都須由作者在互動終端機親自輸入確認碼。單一 Worker 共同開發的原卡已包含一次本機整合，無須再核准整合卡。最終採納或拒絕仍由作者決定。

### 接力

- 額度快用完，或工作可能要換 AI 時，跟 AI 說「用接力做這件事」。專案改到一半也能開始，先前的修改會分開列出並保留。
- 前一個 AI 停掉後，打開另一個 AI 說「接手」。
- 由 Codex 接手時，它要寫入專案外面的工作副本，第一次會問你能不能寫。允許就好，不想每次都問可以照[這裡](.agents/skills/zmaharness/references/relay.md#codex-不能寫入副本)設定。
- 用完的副本不會自動刪除。執行 `python -B -m mah cleanup` 看清單，確認後加 `--apply`。

### 不同的協作方式

| 流程 | 用途 | 操作說明 |
| --- | --- | --- |
| 唯讀審查／研究／委派實作 | 單次唯讀審查或委派 Claude 實作 | [協作規範](.agents/skills/zmaharness/SKILL.md) · [派工與驗收](.agents/skills/zmaharness/references/dispatch.md) |
| 共同開發（`mah joint`） | 主控與 1 位 Worker 分工，同時支援 `--controller` 與 `--controller-id` | [共同開發指南](.agents/skills/zmaharness/references/joint.md) |
| 團隊開發（`mah team`） | 主控與 2 位 Worker（`worker-1`、`worker-2`）多輪協作與討論 | [團隊開發指南](.agents/skills/zmaharness/references/team.md) |
| 接力（`mah relay`） | 一個 AI 自己做的工作，做到一半換另一個接著做 | [接力指南](.agents/skills/zmaharness/references/relay.md) |
| 主控交接 | 已派出 Worker 的共同開發或團隊，換主控時交接租約 | [主控交接指南](.agents/skills/zmaharness/references/handoff.md) |
| 歷史對話匯入 | 離線檢疫並逐項核准要帶入的歷史參考 | [對話匯入指南](.agents/skills/zmaharness/references/import.md) |

**小工作分工通常不會比較快，也不會比較省。** 小工作裡，寫程式往往不是最花時間的部分。寫指示、收件、整合和驗收的時間，會抵掉同時進行省下的時間，而且每位 Worker 都要重新讀專案，額度用得更多。主控自己幾分鐘就能做完的工作，直接做就好。工作夠大、切得成互不相關而且各有測試的幾塊時，才比較可能值得，額度仍然會用得更多。想確認時先用下面的指令估算。

#### 派工前先問值不值得

`mah team suggest` 依你估的時間，建議由主控自己做還是分給 Worker、派誰。只讀模型目錄、本機設定和已存的額度紀錄，不啟動程式、不連網，也不建卡、不核准、不派工。

```powershell
python -B -m mah team suggest --controller claude --parts 3 --solo-minutes 40 --parallel-minutes 15
```

- `--parts` 是可獨立進行的份數，含主控自己那份。交接（`--overhead-minutes`）和驗收（`--verify-minutes`）預設各 5 分鐘。
- 看 `action`：`controller` 是主控自己做，`propose` 是建議派工，`clarify` 是名稱認不得，要先問清楚。理由在 `reasons`，每位 Worker 的提醒在 `notices`。
- `quota` 是 `unknown` 代表沒有可用的額度紀錄，不代表還有額度。
- 作者指定模型時加 `--worker sonnet`，只會考慮那個模型，不會換成別的。也可用 `--effort` 指定思考程度。

#### 整個資料夾一次列入

`mah team prepare` 和 `mah joint prepare` 可用 `--shared-dir` 列入整個唯讀資料夾，不必逐檔寫 `--shared-file`。團隊另有 `--acceptance-only-dir`，裡面的檔案 Worker 看不到。兩個參數都可重複，也能和逐一列出的參數一起用。例如把下面共同開發範例的出卡指令改成：

```powershell
python -B -m mah joint prepare --task-id demo-2 --repo demo-repo --task-file task.md --plan-file plan.json --controller-file app.py --worker-file helper.py --shared-dir .
```

- 只列入 Git 已追蹤的檔案，含子資料夾。展開後逐一寫在卡片上並凍結，之後新增的檔案不會混進來。
- 已分給某人或已逐一列出的檔案不會重複。同一個檔案同時在兩種資料夾裡時，算驗收專用，Worker 看不到。
- 不能分享的檔案會略過，列在輸出的 `left_out`。`reason` 有 `private`（私人或 AI 設定）、`ignored`（被 `.gitignore` 排除）、`secret`（看起來含密碼或金鑰）、`not_text`（不是 UTF-8 文字）和 `unsafe`（連結、子模組、過大或路徑不安全）。核准前請先看過這份清單。
- 資料夾不存在、不在專案內、其實是檔案，或沒有可列入的檔案時，會停下並寫出名稱。逐一列出的檔案不能分享時照樣拒絕，錯誤會寫出是哪個檔案和原因。

#### 共同開發的離線範例

以下範例全程離線，用內建的替身 `fake` 代替 Worker，走完「出卡 → 核准 → 共同開發 → 整合 → 獨立驗收 → 報告」，約 5～10 分鐘。

先在專案外建立一個暫存資料夾與合成 Git 專案 `demo-repo`：

```powershell
mkdir C:\temp\mah-demo; Set-Location C:\temp\mah-demo
mkdir demo-repo
@'
from helper import greet

def main():
    return greet('world')
'@ | Set-Content demo-repo\app.py -Encoding utf8
@'
def greet(name):
    return f'hi {name}'
'@ | Set-Content demo-repo\helper.py -Encoding utf8
@'
import unittest
from app import main

class T(unittest.TestCase):
    def test_main(self):
        self.assertEqual(main(), 'HELLO world!')
'@ | Set-Content demo-repo\test_demo.py -Encoding utf8
git -C demo-repo init -q; git -C demo-repo add .; git -C demo-repo commit -qm init
```

在 `C:\temp\mah-demo` 建立三個 UTF-8 輸入檔：

`task.md`

```markdown
更新問候格式：Worker 將 helper.py 改為回傳大寫 HELLO，主控在 app.py 補上驚嘆號，最後通過 test_demo.py。
```

`plan.json`

```json
[
  {"test_id": "demo-unit", "argv": ["python", "-B", "-m", "unittest", "test_demo.py"], "cwd_relative": "."}
]
```

`edits.json`

```json
{"helper.py": "def greet(name):\n    return f'HELLO {name}'\n"}
```

先讀 `message`。`next_step` 建議一個下一步，執行前要填好 `<...>`。若又指向 `report`，可重讀原報告。等作者明確決定後，才從 `decision_steps` 選採納或拒絕。選用操作要自行加上，例如團隊模擬派工時可用 `--posts-file` 附上 Worker 提問。等待作者回答時，可查 `status`，只把不依賴答案的工作派給 `can_dispatch` 為真的 Worker。

以下依序示範單一 Worker 流程：

```powershell
# 1. 出共同開發卡（不核准、不派工），記下 card_id、card_sha256、controller_workspace
python -B -m mah joint prepare --task-id demo-1 --repo demo-repo --task-file task.md --plan-file plan.json --controller-file app.py --worker-file helper.py --shared-file test_demo.py

# 2. 作者看過 card_text 後核准卡片
python -B -m mah grant approve <card_id> --sha <card_sha256> --via codex_prompt

# 3. 派發離線替身 Worker 編輯 helper.py
python -B -m mah joint dispatch --task-id demo-1 --task-file task.md --edits-file edits.json
```

此時修改 `controller_workspace\app.py`（不要直接改 `demo-repo`），讓 `main()` 回傳 `greet('world') + '!'`，再繼續收件、整合、獨立驗收與產出報告：

```powershell
# 4. 收件、本機確定性整合、獨立驗收與產出交付報告
python -B -m mah joint accept-worker --task-id demo-1
python -B -m mah joint integrate --task-id demo-1
python -B -m mah joint accept --task-id demo-1
python -B -m mah joint report --task-id demo-1
```

此時畫面會輸出完整的交付報告 `text`、`report_sha256` 與修補檔 `patch_path`，而原專案 `demo-repo` 仍維持原樣。作者看過報告後，選擇 `apply` 寫回或 `reject` 拒絕（不自動 `git commit`）：

```powershell
# 5. 作者明確決定採納並寫回（若要拒絕請改用 joint reject）
python -B -m mah joint apply --task-id demo-1 --report-sha256 <report_sha256> --decision-ref final:demo-yes --reason 作者確認報告並採納
```

進階規格（模型目錄與額度快取、清理保留規則與中英文代碼、隔離自測、遮蔽上限、報告與稽核細節）見：
- [操作規格、上限與驗收紀錄](docs/OPERATIONS_AND_LIMITS.md)
- [Adapter 與派工稽核說明](docs/ADAPTERS.md)
- [交付協定](docs/DELIVERY_PROTOCOL.md)

## 常見問題

- **找不到設定檔（`harness.local.toml`）**：執行 `.\setup.ps1` 自動建立，或手動複製 [`harness.local.example.toml`](harness.local.example.toml) 到錯誤訊息顯示的目標路徑（錯誤訊息會直接列出範本位置與複製指令）。
- **指令載到別份副本，或其他專案找不到 `mah`**：執行 `python -B -m mah where` 核對目前載入的 `repo_root` 與 `zmaharness.pth`。若要獨立測試另一份副本，搭配 `PYTHONPATH` 與 `python -s -B -m mah`；若要切換預設副本，在該副本重跑 `.\setup.ps1`。
- **沒裝 Docker 卻遇到隔離自測失敗**：只有團隊開發在 `workers.json` 列出 `dev_tests` 時才需要 Docker。**不用自測就不需要 Docker，拿掉 `dev_tests` 即可**；要使用時依 `python -B -m mah isolation setup` 與 `python -B -m mah isolation check` 的提示區分「未安裝」、「未啟動」與「未準備映像檔」。
- **`mah cleanup --older-than-days 0` 被拒絕**：指令列 `--older-than-days` 只接受 1 以上的正整數；若要停用 `--apply` 清理，請在 `harness.local.toml` 設定 `privacy.retain_run_dirs_days = 0`。詳見 [舊資料清理規則](docs/OPERATIONS_AND_LIMITS.md#舊資料清理規則)。
- **Run 卡住（所有派工被結束碼 13 擋住）**：執行 `python -B -m mah resolve <run_id> --mark-failed --reason "<原因>"` 結束它（勿手動刪除收據檔）。
- **`codex-exec` 以結束碼 17 拒絕並提到 system Codex configuration**：偵測到系統層 Codex 設定檔或機碼（`C:\ProgramData\OpenAI\Codex\` 或 `HKLM\SOFTWARE\Policies\OpenAI\Codex`），無法以 `--ignore-user-config` 排除；自建檔請移除或改名，公司管控環境請改用其他 Worker。
- **Codex 接手後不能寫入工作副本**：見[Codex 不能寫入副本](.agents/skills/zmaharness/references/relay.md#codex-不能寫入副本)。
- **Codex 沙盒或 `ZMAHARNESS_HOME` 被拒**：Codex 沙盒內派工須請求沙盒外執行；`ZMAHARNESS_HOME` 須為絕對路徑，且不可位於任何 Git 專案或雲端同步資料夾（如 OneDrive）內。詳見 [路徑、沙盒與進階設定](docs/OPERATIONS_AND_LIMITS.md#路徑沙盒與進階設定)。
- **找不到 Skill 或 `agy`**：重開主控或開新對話再輸入 `$zmaharness`／`/zmaharness`；自訂 `agy` 路徑可填在 `harness.local.toml` 的 `agy_command`。
- **PowerShell 無法執行腳本**：確認來源與執行原則後，可對單次程序執行 `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\setup.ps1`（`doctor.ps1` 亦同）。

## 移除

1. 刪除 Python 使用者套件目錄中的 `zmaharness.pth`（可用 `python -m site --user-site` 查路徑）。
2. 刪除三處使用者 Skill 目錄：
   - `%USERPROFILE%\.agents\skills\zmaharness\`
   - `%USERPROFILE%\.claude\skills\zmaharness\`
   - `%USERPROFILE%\.gemini\config\skills\zmaharness\`
3. 刪除本機設定與資料目錄 `%LOCALAPPDATA%\zMAHarness\`（若曾自訂 `ZMAHARNESS_HOME` 則刪除該目錄）。
4. 刪除 zMAHarness clone 目錄。

## 離線驗證

在 zMAHarness 根目錄執行（使用合成資料與本機替身）：

```powershell
python -B tests/run_all.py -j 4
```

Windows 未開啟開發人員模式時，符號連結測試會正常略過。

## 開發方式與授權

本專案由作者定義需求、架構與驗收標準，並以多種 AI 模型協作實作與獨立驗收。授權採 MIT，見 [LICENSE](LICENSE)；使用風險見 [DISCLAIMER.md](DISCLAIMER.md)；安全問題回報見 [SECURITY.md](SECURITY.md)。
