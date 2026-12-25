[中文](README.md) | English

# zMAHarness Skill

Let the AI you already use get help from other models, or hand unfinished work to another AI. Work is delegated only with your consent, and you decide whether the result goes into your project.

zMAHarness Skill lives inside the AI you already use and comes with a local CLI tool. It works with Codex, Claude Code and Antigravity. The AI you are using is the controller. It normally finishes the work itself and shows you a card only when another model would help.

## What it can do

| What you want | Feature |
| --- | --- |
| Have another model look for problems or give a second opinion | Read-only review and research, which never edits files |
| Give part of the work to another model | Delegated implementation, or shared development with 1–2 Workers |
| Change to another AI when a quota runs out, without starting over | Relay |

## Delegation

1. **Proposal.** When another model would help, the controller shows a card that names the model and the files it may read and write. You can also ask for it yourself.
2. **Consent.** Nothing is dispatched until you agree. If you decline, the controller continues on its own and does not ask again for the same issue.
3. **Accept.** A Worker that writes code edits only a separate copy. The controller verifies the result independently and gives you a report. Only when you say "accept and apply" is it written back. If you reject it, nothing changes.

The controller usually does small tasks itself. See [ways to collaborate](#ways-to-collaborate) for when splitting the work pays off.

## Relay

Work that one AI does on its own can be continued by another AI when it stops halfway. A relay runs on your computer, calls no model and uses no network.

1. **Start.** When you give the first AI the task, tell it to use a relay. It works in a separate working copy and records a test result after each part.
2. **Take over.** When it stops, open another AI and tell it to take over. The new AI runs one command and sees the goal, the changed files, the last test result and the next step. The previous AI does nothing, and the work can be passed on as often as needed.
3. **Accept.** When the work is done, it is verified independently and you get a report that fits on one screen. As with delegation, you decide whether it is written back.

### How a relay protects your project

- **Nothing changes before you accept.** All edits happen in the working copy. Every file is checked again right before writing back, and any change stops the writeback instead of being overwritten.
- **Only one AI is in charge.** After a takeover, relay commands from the previous AI are refused. If it keeps editing its old copy, the new copy is not affected.
- **You can keep editing the project.** The relay stops and lists what you changed. When you say so, the AI goes on from the current content. Files changed on both sides are never merged automatically, and edits of yours that would be missing are listed for you to decide.
- **An interrupted writeback can be undone.** Only files that were written and not edited since are restored. Files you edited later are left alone, you decide how to finish, and a backup of the original content is kept.
- **Unsafe content is refused.** Changes outside the agreed scope, links, private files and suspected secrets cannot be written back, and the file is named.

Current limits: a takeover works only on the same computer, deleting and renaming files is not supported, and new files excluded by `.gitignore` cannot be written back. The relay refuses commands from the previous AI, but it cannot stop that AI from editing your project files directly. It notices this before writing back and stops.

Every step is described in the [relay guide](.agents/skills/zmaharness/references/relay.md) (Chinese).

To try it, install zMAHarness and paste the two blocks of the [first offline walkthrough](#first-offline-walkthrough). Command messages and reports are in Chinese. Terminology, limits and acceptance records are in [Operations, Limits, and Acceptance Records](docs/OPERATIONS_AND_LIMITS.md) (in Chinese).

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

This walkthrough completes one relay in about a minute, without any model account or network access. It creates all its files in a new folder under `C:\temp`. Paste the whole block:

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$id = Get-Date -Format 'MMddHHmmss'
mkdir "C:\temp\relay-$id\demo\src", "C:\temp\relay-$id\demo\checks" | Out-Null; Set-Location "C:\temp\relay-$id"
'VALUE = 1' | Set-Content demo\src\app.py -Encoding ascii
'import sys; sys.exit("VALUE = 2" not in open("src/app.py").read())' | Set-Content demo\checks\check.py -Encoding ascii
git -C demo init -q; git -C demo add .; git -C demo -c user.name=demo -c user.email=demo@example.com commit -qm init
'Change VALUE to 2' | Set-Content task.md -Encoding ascii
'[{"test_id": "value", "argv": ["python", "-B", "checks/check.py"]}]' | Set-Content plan.json -Encoding ascii

# The first AI starts, edits the working copy and stops halfway
$a = python -B -m mah relay start --task-id "relay-$id" --repo demo --task-file task.md --plan-file plan.json --dir src --controller claude | ConvertFrom-Json
'VALUE = 2' | Set-Content "$($a.workspace)\src\app.py" -Encoding ascii

# The second AI takes over and sees the goal and what was changed
$b = python -B -m mah relay takeover --task-id "relay-$id" --from-turn 1 --controller codex | ConvertFrom-Json
"Goal: $($b.goal)"; "Changed so far: $($b.changes.items.path)"; "Next: $($b.message)"

# Independent verification, then the report
python -B -m mah relay verify --task-id "relay-$id" --lease $b.lease | Out-Null
$r = python -B -m mah relay report --task-id "relay-$id" --lease $b.lease | ConvertFrom-Json
$r.text; "The project still says: $(Get-Content demo\src\app.py)"
```

You now see the report, while the project still has its original content. Read it, and paste this only if you accept:

```powershell
Invoke-Expression $r.decision_steps.apply | Out-Null
"After writing back: $(Get-Content demo\src\app.py)"
```

In real use you do not type these commands. Tell the AI to use a relay, or to take over. It follows the [relay guide](.agents/skills/zmaharness/references/relay.md) and shows you the report.

## Daily workflow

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

### Relay

- When a quota is running low, or the work may move to another AI, tell the AI to use a relay. You can start with a half-finished project. Earlier edits are listed separately and kept.
- When the previous AI has stopped, open another AI and tell it to take over.
- Codex has to write to the working copy outside your project, so it asks for permission the first time. Allow it, or [set it up once](.agents/skills/zmaharness/references/relay.md#codex-不能寫入副本) (Chinese).
- Old working copies are not deleted automatically. Run `python -B -m mah cleanup` to list them, then add `--apply`.

### Ways to collaborate

| Workflow | Purpose | Guide |
| --- | --- | --- |
| Read-only review / research / delegated implementation | Single-shot read-only analysis or delegated Claude implementation (T4 enabled by default, T5 explicit) | [SKILL.md](.agents/skills/zmaharness/SKILL.md) · [dispatch.md](.agents/skills/zmaharness/references/dispatch.md) |
| Joint development (`mah joint`) | Controller + 1 Worker; accepts both `--controller` and `--controller-id` | [joint.md](.agents/skills/zmaharness/references/joint.md) |
| Team development (`mah team`) | Controller + 2 Workers (`worker-1`, `worker-2`) with rounds and discussion | [team.md](.agents/skills/zmaharness/references/team.md) |
| Relay (`mah relay`) | One AI's own work, continued by another AI when it stops halfway | [relay.md](.agents/skills/zmaharness/references/relay.md) |
| Controller handoff | Lease transfer for joint or team tasks that already dispatched a Worker | [handoff.md](.agents/skills/zmaharness/references/handoff.md) |
| Conversation import | Offline quarantine and item-by-item author approval for historical references | [import.md](.agents/skills/zmaharness/references/import.md) |

**Splitting a small task is usually neither faster nor cheaper.** In a small task, writing code is often not what takes the most time. Writing instructions, collecting results, integrating and verifying use up the time gained by working in parallel, and every Worker has to read the project again, which costs more quota. If the controller can finish in a few minutes, let it. Splitting is more likely to pay off when the work is large and falls into independent parts with their own tests, and it still costs more quota.

**Ask before delegating.** `mah team suggest` estimates whether splitting the work saves time and who could take it. It only reads the model catalog, local settings and stored quota records. It starts nothing, uses no network, and never issues, approves or dispatches a card. `unknown` quota does not mean quota is available. Add `--worker <model>` to consider only that model.

```powershell
python -B -m mah team suggest --controller claude --parts 3 --solo-minutes 40 --parallel-minutes 15
```

**Include a whole folder.** `mah team prepare` and `mah joint prepare` accept a repeatable `--shared-dir`; `mah team prepare` also accepts `--acceptance-only-dir`, whose files Workers cannot see. Only Git-tracked files are expanded, each one is listed on the card and frozen with it. Files that cannot be shared are skipped and reported in `left_out` with a `reason` (`private`, `ignored`, `secret`, `not_text` or `unsafe`). A file listed one by one is still refused, and the error names the file and the reason.

#### Joint development walkthrough

This walkthrough uses the built-in offline double `fake` in place of a Worker and takes 5–10 minutes, without network calls, model accounts, or Docker.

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
- **Codex cannot write to the working copy after taking over**: see [the relay guide](.agents/skills/zmaharness/references/relay.md#codex-不能寫入副本) (Chinese).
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
