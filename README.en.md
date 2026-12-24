[中文](README.md) | English

# zMAHarness

zMAHarness is a Skill plus local CLI tool that lets your AI agent (Codex Desktop, Claude Code, or Antigravity), with the **author's** explicit consent, ask other models for read-only reviews, second opinions, or research—or run delegated implementation, joint development, and two-worker team development in isolated copies. Results are always verified independently by the controller and written back only after the author decides.

zMAHarness follows a **Single-Agent First** workflow: the controller normally works on its own, proposes a card only when collaboration has clear value, and never modifies your repository silently. For full terminology, per-worker live acceptance records, cleanup, masking, and audit specifications, see [Operations, Limits, and Acceptance Records](docs/OPERATIONS_AND_LIMITS.md) (in Chinese).

## First-time setup

### 1. Requirements

- **Required (including offline walkthrough)**: Windows 11, Git, PowerShell 5.1 or 7, Python 3.11+ (`python.exe` on PATH with user site-packages enabled). The offline walkthrough needs **no** model accounts, external CLIs, or Docker.
- **Controller UI (for daily collaboration)**: [Codex Desktop](https://openai.com/codex/), [Claude Code](https://code.claude.com/docs/), or [Antigravity](https://antigravity.google/).
- **Optional real Worker CLIs**: Gemini (`agy`), Claude (`claude`), GPT (`codex`), or local OpenAI-compatible API; see [Worker details](docs/OPERATIONS_AND_LIMITS.md#worker-環境細節與驗收狀態).
- **Optional Docker Desktop**: needed only when a team task lists `dev_tests` for isolated self-tests. If you do not use `dev_tests`, you do not need Docker.

To install Python in a regular PowerShell terminal, run `winget install -e --id Python.Python.3.13` (or install from python.org and check **Add python.exe to PATH**). If `python.exe` points to `Microsoft\WindowsApps` and fails, disable the `python.exe` and `python3.exe` aliases under Settings → Apps → Advanced app settings → App execution aliases, then reopen the terminal.

### 2. Install and create config

**Standard install (recommended)** in a regular PowerShell terminal (outside an AI agent's restricted sandbox):

```powershell
git clone https://github.com/zm0204/zMAHarness.git
Set-Location zMAHarness
.\setup.ps1
```

`setup.ps1` uses standard user privileges to:
1. Register `zmaharness.pth` in your Python user site-packages so `python -B -m mah` works from any project.
2. Copy [`harness.local.example.toml`](harness.local.example.toml) to `%LOCALAPPDATA%\zMAHarness\harness.local.toml` (defaults enable `["codex-exec", "gui-terra", "agy-print", "claude-print"]` and `approval.mode = "codex_prompt"`; existing configs are kept as-is).
3. Install the Skill (including `references/`) to all three locations:
   - `%USERPROFILE%\.agents\skills\zmaharness\`
   - `%USERPROFILE%\.claude\skills\zmaharness\`
   - `%USERPROFILE%\.gemini\config\skills\zmaharness\`

**Manual / isolated setup without `setup.ps1`**: create a folder outside any Git repository or cloud-synced directory, copy [`harness.local.example.toml`](harness.local.example.toml), and set `ZMAHARNESS_HOME`:

```powershell
New-Item -ItemType Directory -Force 'C:\temp\mah-home' | Out-Null
Copy-Item -LiteralPath '.\harness.local.example.toml' -Destination 'C:\temp\mah-home\harness.local.toml'
$env:ZMAHARNESS_HOME = 'C:\temp\mah-home'
$env:PYTHONPATH = (Get-Location).Path
```

> If another copy is already registered in `zmaharness.pth`, run `python -s -B -m mah ...` with `PYTHONPATH` to avoid loading the wrong copy.

### 3. Verify installation and loaded copy

```powershell
# Confirm which zMAHarness copy and config file are loaded (offline, read-only)
python -B -m mah where

# Run pure offline checks without querying quotas or writing routing_cache.json
.\doctor.ps1 -Offline
```

- `python -B -m mah where` prints the resolved `repo_root`, `package_path`, `config_path`, and `example_config_path`, and flags `copy_mismatch: true` if `zmaharness.pth` points to a different copy.
- `.\doctor.ps1 -Offline` checks Python, CLI import, TOML config, cleanup counts, and all three Skill directories offline. Running `.\doctor.ps1` without `-Offline` also runs CLI login/quota checks and model detection (which writes `state\routing_cache.json`).
- Only `[失敗]` causes exit code 1; `[需人工驗證]` and V1 `[未使用]` do not fail the check.

### First offline walkthrough

This walkthrough uses the built-in offline double `fake` and produces your first delivery report in 5–10 minutes without any network calls, model accounts, or Docker.

Create a temporary folder and synthetic Git repository `demo-repo` outside existing Git projects:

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

Create three UTF-8 input files in `C:\temp\mah-demo`:

`task.md`

```markdown
Update the greeting: the Worker changes helper.py to return uppercase HELLO, the controller adds an exclamation mark in app.py, and test_demo.py verifies both.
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

Read `message` first. The suggested `next_step` is one option. Fill in `<...>` before running it. A repeated `report` retrieves the original report. Choose from `decision_steps` only after the author explicitly accepts or rejects it. Add optional flags yourself, such as `--posts-file` for questions from a simulated team Worker. While waiting for an answer, check `status` and dispatch only independent work to Workers with `can_dispatch` set to true.

Follow the single-Worker example below:

```powershell
# 1. Prepare a joint card (does not approve or dispatch); note card_id, card_sha256, controller_workspace
python -B -m mah joint prepare --task-id demo-1 --repo demo-repo --task-file task.md --plan-file plan.json --controller-file app.py --worker-file helper.py --shared-file test_demo.py

# 2. Approve the card after reviewing card_text
python -B -m mah grant approve <card_id> --sha <card_sha256> --via codex_prompt

# 3. Dispatch the offline double Worker to edit helper.py
python -B -m mah joint dispatch --task-id demo-1 --task-file task.md --edits-file edits.json
```

Edit `controller_workspace\app.py` (never edit `demo-repo` directly) so `main()` returns `greet('world') + '!'`, then collect, integrate, run independent acceptance, and generate the delivery report:

```powershell
# 4. Accept worker, run local deterministic integration, verify, and build the report
python -B -m mah joint accept-worker --task-id demo-1
python -B -m mah joint integrate --task-id demo-1
python -B -m mah joint accept --task-id demo-1
python -B -m mah joint report --task-id demo-1
```

Inspect the full report `text`, `report_sha256`, and `patch_path` while `demo-repo` stays untouched. After the author decides, either apply or reject (changes are never auto-committed):

```powershell
# 5. Apply after explicit author approval (or use joint reject to discard)
python -B -m mah joint apply --task-id demo-1 --report-sha256 <report_sha256> --decision-ref final:demo-yes --reason "Author reviewed and accepted"
```

## Daily workflow

### Relay: one AI stops halfway, another finishes

When a quota suddenly runs out, open another AI and tell it to take over. It runs one line from `mah relay list` and sees the goal, the changed files, the last test result and the next step. The previous AI does nothing. Work happens in a separate copy, so your project does not change until you say "accept and apply". A relay dispatches no Worker and calls no model.

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
mkdir C:\temp\mah-relay | Out-Null; Set-Location C:\temp\mah-relay; mkdir demo\src, demo\checks | Out-Null
'VALUE = 1' | Set-Content demo\src\app.py -Encoding ascii
'import sys; sys.exit("VALUE = 2" not in open("src/app.py").read())' | Set-Content demo\checks\check.py -Encoding ascii
git -C demo init -q; git -C demo add .; git -C demo commit -qm init
'Change VALUE to 2' | Set-Content task.md -Encoding ascii
'[{"test_id": "value", "argv": ["python", "-B", "checks/check.py"]}]' | Set-Content plan.json -Encoding ascii

# The first AI starts, then stops halfway
$a = python -B -m mah relay start --task-id relay-1 --repo demo --task-file task.md --plan-file plan.json --dir src --controller claude | ConvertFrom-Json
'VALUE = 2' | Set-Content "$($a.workspace)\src\app.py" -Encoding ascii

# The second AI takes over from the list, verifies and reports
python -B -m mah relay list
$b = python -B -m mah relay takeover --task-id relay-1 --from-turn 1 --controller codex | ConvertFrom-Json
python -B -m mah relay verify --task-id relay-1 --lease $b.lease
$r = python -B -m mah relay report --task-id relay-1 --lease $b.lease | ConvertFrom-Json
$r.text

# Run this only after you have read the report and said "accept and apply"
Invoke-Expression $r.decision_steps.apply
```

You can keep editing the project meanwhile. The relay stops and lists what changed, and when you say so the AI goes on from the current content without overwriting your edits. Deleting and renaming files are not supported yet. See the [relay guide](.agents/skills/zmaharness/references/relay.md) (Chinese) for every step. Command messages and the report are in Chinese.

### Collaborating in any project

Open your target Git project in your controller. Invoke `$zmaharness` in Codex Desktop or `/zmaharness` in Claude Code, or simply assign development work. When a T1–T5 trigger matches, the controller runs read-only `python -B -m mah route` (checking the Git repo, local config, Worker login/quota, and model selection) and shows a **[zMAHarness Collaboration Proposal]** card.

- **Decline**: the controller continues on its own and does not ask again for the same issue.
- **Continue collaborating**: pick the recommended or alternate model, or type overrides for model/effort/scope. The controller dispatches, independently checks the result, and decides what to adopt.

| Review mode | When to use |
| --- | --- |
| **Context-Bundle** | 1–2 core files fit in full inside the default 32 KB task limit, including uncommitted changes. |
| **Disposable Worktree** | Multiple or larger files, or tracing related files. Project AI settings (`.claude/`, `AGENTS.md`, etc.) are automatically excluded; see [detailed rules](docs/OPERATIONS_AND_LIMITS.md#路徑沙盒與進階設定). |

### Trust model for consent

- **In-conversation approval (`codex_prompt`, default)**: after the author agrees in chat, the controller runs `python -B -m mah grant approve --via codex_prompt`. The CLI verifies the card hash, scope, and count, but cannot stop a controller that ignores the Skill.
- **Terminal approval (`manual_cli`)**: set `approval.mode = "manual_cli"` in `harness.local.toml` to require the author to type an interactive confirmation code in a terminal for every approval and final writeback/rejection decision. The original single-Worker joint card covers one local integration. No separate integration card approval is needed. The author still decides whether to apply or reject the result.

### Implementation & multi-worker workflows

| Workflow | Purpose | Guide |
| --- | --- | --- |
| Read-only review / research / delegated implementation | Single-shot read-only analysis or delegated Claude implementation (T4 enabled by default, T5 explicit) | [SKILL.md](.agents/skills/zmaharness/SKILL.md) · [dispatch.md](.agents/skills/zmaharness/references/dispatch.md) |
| Joint development (`mah joint`) | Controller + 1 Worker; accepts both `--controller` and `--controller-id` | [joint.md](.agents/skills/zmaharness/references/joint.md) |
| Team development (`mah team`) | Controller + 2 Workers (`worker-1`, `worker-2`) with rounds and discussion | [team.md](.agents/skills/zmaharness/references/team.md) |
| Relay (`mah relay`) | One AI's own work, continued by another AI when it stops halfway | [relay.md](.agents/skills/zmaharness/references/relay.md) |
| Controller handoff | Lease transfer for joint or team tasks that already dispatched a Worker | [handoff.md](.agents/skills/zmaharness/references/handoff.md) |
| Conversation import | Offline quarantine and item-by-item author approval for historical references | [import.md](.agents/skills/zmaharness/references/import.md) |

**Ask before delegating.** `mah team suggest` estimates whether splitting the work saves time and who could take it. It only reads the model catalog, local settings and stored quota records. It starts nothing, uses no network, and never issues, approves or dispatches a card. `unknown` quota does not mean quota is available. Add `--worker <model>` to consider only that model.

```powershell
python -B -m mah team suggest --controller claude --parts 3 --solo-minutes 40 --parallel-minutes 15
```

**Include a whole folder.** `mah team prepare` and `mah joint prepare` accept a repeatable `--shared-dir`; `mah team prepare` also accepts `--acceptance-only-dir`, whose files Workers cannot see. Only Git-tracked files are expanded, each one is listed on the card and frozen with it. Files that cannot be shared are skipped and reported in `left_out` with a `reason` (`private`, `ignored`, `secret`, `not_text` or `unsafe`). A file listed one by one is still refused, and the error names the file and the reason.

Detailed specifications (model catalog and quota cache, cleanup retention rules and reason codes, isolated self-tests, masking limits, report/audit details, and live acceptance records including WSL2 Ubuntu 26.04):
- [Operations, Limits, and Acceptance Records](docs/OPERATIONS_AND_LIMITS.md)
- [Adapters and Run Audit](docs/ADAPTERS.md)
- [Delivery Protocol](docs/DELIVERY_PROTOCOL.md)

## Troubleshooting

- **Missing `harness.local.toml`**: run `.\setup.ps1`, or copy [`harness.local.example.toml`](harness.local.example.toml) to the target path shown in the error message (which prints both the template path and copy command).
- **Wrong copy loaded, or `mah` not found in other projects**: run `python -B -m mah where` to inspect `repo_root` and `zmaharness.pth`. Use `python -s -B -m mah` with `PYTHONPATH` for isolated testing, or re-run `.\setup.ps1` from the copy you want to register.
- **Docker errors when you do not need self-tests**: Docker is only needed when `workers.json` includes `dev_tests`. Remove `dev_tests` if you do not need isolated self-tests; otherwise run `python -B -m mah isolation setup` and `python -B -m mah isolation check`, which distinguish missing Docker, stopped Docker Desktop, and unprepared image.
- **`mah cleanup --older-than-days 0` refused**: CLI `--older-than-days` requires an integer `>= 1`. To disable `--apply` cleanup, set `privacy.retain_run_dirs_days = 0` in `harness.local.toml`. See [cleanup rules](docs/OPERATIONS_AND_LIMITS.md#舊資料清理規則).
- **Stuck Run (dispatches blocked with exit code 13)**: run `python -B -m mah resolve <run_id> --mark-failed --reason "<reason>"`; do not manually delete receipt files.
- **`codex-exec` refused with exit code 17 (system Codex configuration)**: remove/rename self-created files under `C:\ProgramData\OpenAI\Codex\`, or use another Worker on company-managed machines.
- **Codex sandbox / `ZMAHARNESS_HOME` refused**: dispatch must run outside the sandbox; `ZMAHARNESS_HOME` must be an absolute path outside any Git repo or cloud-synced folder (such as OneDrive). See [sandbox and path rules](docs/OPERATIONS_AND_LIMITS.md#路徑沙盒與進階設定).
- **Skill or `agy` not found**: restart the controller or start a new chat before invoking `$zmaharness` / `/zmaharness`; set `agy_command` in `harness.local.toml` for custom `agy` locations.
- **PowerShell script execution blocked**: after verifying source and policy, run `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\setup.ps1` (same for `doctor.ps1`).

## Uninstall

1. Remove `zmaharness.pth` from your Python user site-packages directory (`python -m site --user-site`).
2. Remove all three user Skill directories:
   - `%USERPROFILE%\.agents\skills\zmaharness\`
   - `%USERPROFILE%\.claude\skills\zmaharness\`
   - `%USERPROFILE%\.gemini\config\skills\zmaharness\`
3. Remove `%LOCALAPPDATA%\zMAHarness\` (or your custom `ZMAHARNESS_HOME` folder).
4. Delete the zMAHarness clone directory.

## Offline verification

Run from the root of the zMAHarness clone (synthetic data and local stand-ins only):

```powershell
python -B tests/run_all.py -j 4
```

On Windows without Developer Mode, symlink tests are skipped normally.

## How this was built & License

The author defined the requirements, architecture, and acceptance criteria. Multiple AI models collaborated on implementation and independent verification. Licensed under MIT ([LICENSE](LICENSE)); see [DISCLAIMER.md](DISCLAIMER.md) and [SECURITY.md](SECURITY.md).
