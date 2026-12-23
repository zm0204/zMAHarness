[中文](README.md) | English

# zMAHarness

zMAHarness is a Skill plus a CLI tool that lets your AI agent (Codex, Claude Code, or Antigravity), with your consent, ask other models to review, give a second opinion, or research, and then has the controller verify the results itself.

zMAHarness follows a **Single-Agent First** workflow. The controller agent (Codex Sol High by default for daily work) normally completes tasks on its own. When a critical change would benefit from an independent review, the controller proposes a collaboration and dispatches work only after you agree in the conversation. The controller independently checks the worker's results, decides which suggestions to adopt, and continues the original task.

## Requirements

- **Operating system** Windows 11.
- **Controller** [Codex Desktop](https://openai.com/codex/), [Claude Code](https://code.claude.com/docs/), or [Antigravity](https://antigravity.google/).
- **Gemini Worker (default)** Install the Antigravity CLI (`agy`) from the [official Google documentation](https://antigravity.google/docs/install?tab=cli) and sign in with a personal Google AI Pro subscription. See `python -B -m mah models` for the curated model tiers and the models currently available to your account. Orchestrator models whose IDs start with `gemini-pro-orchestrator-` start their own subagents, and whether the `--settings` deny rules bind those subagents is unverified, so zMAHarness always refuses them (exit code 2 at card creation and dispatch).
- **Claude Worker (optional)** Install the Claude Code CLI with `npm install -g @anthropic-ai/claude-code`, then sign in with your Claude account by running `claude auth login` (or run `claude` and follow the prompts). zMAHarness passes no API key variable to the Worker (it removes every `ANTHROPIC_` variable), and before showing a card it runs `claude auth status` to confirm that the CLI is signed in with a Claude subscription account; no card is shown when the CLI is signed out, the sign-in has expired, or it uses an API key, `apiKeyHelper`, or a third-party provider. With both checks in place, the Worker uses your Claude subscription and shares the same usage limit as your everyday use of Claude; actual billing still follows your Anthropic account settings. Running `claude` yourself in a terminal is not covered by these checks. Residual risk: your user-level `~/.claude/CLAUDE.md` and user settings such as hooks in `~/.claude/settings.json` are still loaded into the Worker and no flag turns them off; keep them free of anything that writes files, reaches the network, or changes instructions. zMAHarness only launches the native `claude.exe` inside the package, never through npm's `claude.cmd` shim.
- **GPT Worker (optional)** Install the Codex CLI with `npm install -g @openai/codex`, then sign in with your ChatGPT account by running `codex login`. zMAHarness passes no API key variable to the Worker (it removes every `OPENAI_` variable and every `CODEX_` variable except `CODEX_HOME`), and before showing a card it runs `codex login status` to confirm that the CLI is signed in with a ChatGPT account; no card is shown when the CLI is signed out or signed in with an API key. With both checks in place, the Worker uses your ChatGPT subscription and shares the same usage limit as your everyday use of Codex (`codex-exec` and Codex Desktop draw on the same ChatGPT quota, so the Worker fails once Desktop has used it up); actual billing still follows your OpenAI account settings. A tool item in JSONL makes the result ineligible for acceptance. `codex-exec` **supports Context-Bundle only**. GPT code-mode models may see `functions.exec` and `functions.wait`, whose execution backend must be disabled. Tool declarations are probed automatically before each dispatch, and unknown tools registered by a newer CLI are refused. See `python -B -m mah models` for the GPT models and effort levels available to your account (see the [adapter documentation](docs/ADAPTERS.md#codex-exec) for probe details). If Codex exposes an official no-tools entry point, it will replace this check. Codex may still load global `AGENTS.md` or refresh model metadata during a real run. See the [adapter documentation](docs/ADAPTERS.md#codex-exec). Last tested version: codex-cli 0.169.0 (see the [smoke record](docs/v2/CODEX_SMOKE_TEST.md)). The version is not pinned: after an upgrade, the feature and tool declaration checks run before each dispatch and refuse it if they fail. zMAHarness only launches the native `codex.exe` inside the package, never through npm's `codex.cmd` shim.
- **Local tools** Git, PowerShell 5.1 or 7, Python 3.11 or later. Add the `python.exe` you intend to use to PATH, and enable the Python user site-packages directory.

In a regular PowerShell terminal, run `winget install -e --id Python.Python.3.13`, or install from python.org and select **Add python.exe to PATH**. If `python.exe` points into `Microsoft\WindowsApps` and cannot run, it is a Microsoft Store placeholder, not a working Python installation. Disable the `python.exe` and `python3.exe` aliases under Settings → Apps → Advanced app settings → App execution aliases, then reopen the terminal before installing.

## Worker acceptance status

| Worker | Acceptance scope |
| --- | --- |
| Gemini | **Historical acceptance**. T5 triggered a cross-project Second Opinion on the author's real Python project (a table-comparison tool), requesting `gemini-3.8-flash-high · high` via `agy-print` in Context-Bundle mode. The controller adopted the suggestions after independent checking, and the ledger recorded `SUCCEEDED`/`ACCEPTED`. **Offline tests** validate re-collection and the Verifier against a de-identified real receipt from a Flash Low Review. At the time, acceptance was still pending for other models, effort levels, and the Research template. Claude (`agy-print`) had passed Disposable Worktree acceptance before the mode was disabled for that adapter. Flash has been removed from the agy account and Hydrogen takes its place. Hydrogen low passed a live dispatch acceptance test on 2026-12-03 with `agy` 1.5.16. |
| Claude (`agy-print`) | **Real dispatch accepted**: `claude-sonnet-5-5-medium`, Disposable Worktree, Review, `SUCCEEDED`/`ACCEPTED` (2026-11-18); the review target was zMAHarness itself. **Disposable Worktree was disabled after security testing on 2026-12-03.** With Claude, agy puts explanatory text before the JSON; this output is allowed since `28d8a9a`. |
| Claude (`claude-print`) | **Real dispatch accepted** for the author's real Python project (a table-comparison tool) with `sonnet · medium` and `opus · medium`. Both were Context-Bundle Reviews and ended in `SUCCEEDED`/`ACCEPTED`. The Opus run was accepted on 2026-11-15, and the Worker reported `claude-opus-5-5`. Delegated implementation passed live acceptance on Windows with Claude Code CLI `2.1.336` (`sonnet`, effort `low`). Live negative cases covered reads and writes to paths outside the workspace (including UNC paths, device paths, 8.3 short names, junctions, and symlinks), access to `.git` in the source repository, alternate data streams (ADS), prompt injection, protection of the parent process's API key from disclosure, interruption, a high-risk finding blocked by the safety gate, and delivery rejected by the controller. Timeout is covered only by automated tests. Linux currently has automated test coverage only, with live acceptance still pending. |
| GPT (`codex-exec`) | **Real dispatch accepted**: the author's real Python project (a table-comparison tool), Claude Code as the controller, `gpt-5.6-terra · medium`, Context-Bundle, `SUCCEEDED`/`ACCEPTED`; `gpt-6.2-sol · low` and `gpt-6.2-sol · medium`, Context-Bundle, `SUCCEEDED`/`ACCEPTED` (2026-11-19). The default GPT recommendation is `gpt-6.2-sol`; `gpt-6.1-terra` is now selectable only, because its one real dispatch produced no output and timed out after 900 seconds. Context-Bundle only. |
| Terra GUI | V1 file handoff was once tested in an isolated environment. Formal V2 GUI dispatch has not been accepted yet. |
| API Worker (`openai-api`) | LM Studio passed real dispatch acceptance on 2026-12-02. Cloud providers are not yet supported. [Acceptance record](docs/v2/API_SMOKE_TEST.md) |

Run `python -B -m mah models` (`--all` to list unclassified IDs, `--refresh` to bypass cache) to inspect the model catalog, account detection results, and quota status.

## Terms

| Term | Meaning |
| --- | --- |
| Controller | The AI agent you normally talk to (Codex Desktop, Claude Code, or Antigravity). It owns the original task, proposes collaboration, and verifies the Worker's results. |
| Worker | Another model that receives the dispatched work. It runs through a local CLI (`agy`, `claude`, `codex`) and performs read-only analysis only. |
| Adapter | The zMAHarness module that launches one kind of Worker CLI: `agy-print` (Gemini), `claude-print` (Claude), `codex-exec` (GPT). |
| Card | The collaboration proposal the controller shows in the conversation, listing the model, task, and scope, and waiting for your consent. |
| Grant | The authorization record created when you agree to a card. It binds the scope and the number of dispatches. |
| Run | One dispatch. Each Run has its own Run ID, receipts, and result. |
| Ledger | A local SQLite database that records cards, Grants, Runs, and acceptance status. |
| T1–T5 | The five triggers for proposing collaboration: T1 the same error still fails after several different fixes; T2 a change touches high-risk paths and has a large diff; T3 a lot of reading is needed for a small output; T4 the controller's quota usage is high; T5 you ask for collaboration yourself. Thresholds are in `[triggers]` in the local TOML. |

## Quick start in three steps

Run `setup.ps1` in a regular PowerShell terminal, not in an AI agent's restricted sandbox. Setup writes to the current user's Python site-packages and Skill directories.

```powershell
# 1. Clone and enter the project
git clone https://github.com/zm0204/zMAHarness.git
Set-Location zMAHarness

# 2. Install for the current Windows user
.\setup.ps1

# 3. Check the environment
.\doctor.ps1
```

Setup creates `.local/settings.json` and a working directory inside the clone (used by the V1 file handoff flow; reused if they already exist, and never tracked by Git), and creates the local configuration `%LOCALAPPDATA%\zMAHarness\harness.local.toml`. It registers the engine path, written as an ASCII-escaped literal, in `zmaharness.pth` under the current Python's user site-packages directory, so clone paths containing Chinese characters are supported. The full Skill (including `references/`) is installed to the following three locations.

- `%USERPROFILE%\.agents\skills\zmaharness\`
- `%USERPROFILE%\.claude\skills\zmaharness\`
- `%USERPROFILE%\.gemini\config\skills\zmaharness\`

Re-running keeps the existing TOML and V1 local settings and updates the engine registration and all three Skill copies. Installation needs only standard user privileges, and the Python side uses only the standard library. Doctor can check the CLI import, hints of an `agy.exe` installation, the local TOML, and the Codex and Claude Code Skill copies offline. Actual sign-in, model availability, and Skill loading in the controller UI must be confirmed when you use it.

Each Doctor line starts with `[通過]` (pass), `[警告]` (warning), `[需人工驗證]` (needs manual check), or `[失敗]` (fail); Doctor output is in Chinese. Only `[失敗]` makes the exit code 1. `[需人工驗證]` marks items Doctor cannot confirm offline (such as sign-in state) and does not mean the installation is broken. An optional Worker that is not installed shows as `[需人工驗證]`; ignore it if you do not use that Worker. The final section, 「V1 檔案交接（舊版相容）」 (V1 file handoff, legacy), only concerns the old GUI file handoff flow.

An existing local TOML keeps its `adapters.enabled` list and never gains new Workers automatically. To use the Claude Worker, add `"claude-print"` to `adapters.enabled` yourself; Doctor shows the line to use when it finds the claude executable but the Worker is not enabled.

The Skill was previously named `harness`. When setup is re-run, it removes an old `harness` directory under `.agents/skills` or `.claude/skills` if it confirms that the directory belongs to an old install of this project. It keeps other Skills with the same name and prints a warning.

## Collaborating in any project

After installation, open the Git project you want to work on with your chosen controller. Invoke it with `$zmaharness` in Codex Desktop, or `/zmaharness` in Claude Code. You can also simply assign development work; when the collaboration conditions are met, the controller shows a **[zMAHarness Collaboration Proposal]** card in the conversation (shown as 「【zMAHarness 協作建議】」 in a Chinese environment), listing the trigger, the suggested model, the task and scope, the authorization limits, and the reason for collaborating. The card and replies use the language you asked in; the brand, model IDs, and command names stay in their original form.

Before showing a card, the controller runs a single read-only `mah route` call, which combines the existing `mah preflight` checks (local Git project, local config, enabled Worker and executable, Claude/GPT subscription sign-in), account model detection, and quota lookup, and selects options 2 (recommended) and 3 (alternate) with cross-family priority; when you type a model or alias by hand, the controller resolves it with `mah route --override`. If checks fail or every available Worker is cooling down or out of quota, no card is shown; the controller explains why and continues the original task by itself. `mah preflight` remains available for standalone checks. A "not a Git project" or "cannot check the Git project" message can also mean that the target is outside the controller's current working folder or that the sandbox blocks access to it; open the controller in that project and try again.

- **Decline** The controller immediately continues the original task by itself and will not ask again about the same issue.
- **Continue collaborating** You can choose the suggested model or the alternative model, or type to adjust the model or effort level, or to narrow the file scope. The controller prepares the data and a Grant according to your choice, dispatches the work, verifies the result independently, and decides whether to adopt it. In-conversation approval (`codex_prompt`) always allows exactly 1 dispatch per card; terminal approval (`manual_cli`) allows a Disposable Worktree card up to `limits.max_dispatches_per_grant`, and a Context-Bundle card allows 1 dispatch in either mode.

`python -B -m mah --help` can be run from other project directories. Both `--repo` and the dispatch card's `repo_root` should point to **the root of the target Git project you are currently working on**. The zMAHarness clone directory is where the Python engine lives.

| Review mode | When to use |
| --- | --- |
| **Context-Bundle** | 1–2 core files can be packaged in full within the default 32 KB task limit. Complete uncommitted files can be reviewed. |
| **Disposable Worktree** | Multiple files, large files, or when related files need to be traced. The snapshot includes uncommitted changes and new files that match the rules, and if necessary creates a local anonymous commit only on a detached HEAD. Project AI settings (`.claude/`, `CLAUDE.md`, `CLAUDE.local.md`, `.mcp.json`, `AGENTS.md`, `AGENTS.override.md`, `.agents/`, `.agent/`, `.gemini/`, `GEMINI.md`, at any depth) are left out of the snapshot, so the Worker never sees them. |

Both modes bind the approved scope and keep receipts. Even after verification succeeds, the controller still decides whether to adopt the result. If the submission state is unknown, check the existing receipts and results first. The worker and the controller use the same Windows account; the read-only restriction relies on the CLI's session settings, and tool behavior has not been fully verified at the OS level. See the [collaboration rules](.agents/skills/zmaharness/SKILL.md) and [usage risks](DISCLAIMER.md).

### Trust model for consent

- **In-conversation approval (`codex_prompt`, default)**: after you agree in the controller conversation, the controller runs `mah grant approve --via codex_prompt` to record your consent. That record is written by the controller; the CLI can check the card hash, scope, and count, but it cannot stop a controller that does not follow the Skill from writing it.
- **Terminal approval (`manual_cli`)**: if you need a hard guarantee, set `approval.mode = "manual_cli"` in the local TOML. Every card must then be approved by you in an interactive terminal with `mah grant approve <card_id> --sha <full SHA-256> --via manual_cli`, typing the confirmation code shown on screen; `--via codex_prompt` is refused with exit code 10. The default `codex_prompt` mode accepts both.

### Delegated implementation

Standalone delegation supports only `claude-print`. Joint and team development can also use `codex-exec`, where the model proposes edits and mah applies them; this has not been accepted with a real model yet. The controller creates a card with `mah delegate prepare` only when the user explicitly requests delegated implementation (T5). Each dispatch requires the user's consent.
`mah route --task delegate_implement --mode worktree` checks eligibility for a Git-free `directory-v1` snapshot with `claude-print / sonnet / low` as the default and ranks using existing quota snapshots. It rejects same-family recommendations for a Claude controller and rejects `--mode bundle`.

The Worker has only the `Read` and `Edit` tools, cannot run commands, and can make changes only in a disposable workspace. Delivery must pass the safety gate and the controller's acceptance checks. Changes are never merged automatically. Write dispatches allow updates within the same minor release series (`2.1.x`) and are refused if the minor or major version changes.

## Local configuration and troubleshooting

- **Model catalog, local overrides, and quota awareness**:
  - **Model catalog**: [`mah/model_catalog.toml`](mah/model_catalog.toml) holds the maintainer-managed model tiers, aliases, and task routing rules; a `git pull` takes effect immediately without re-syncing the Skill. Models absent from the catalog stay "unclassified" (manually selectable, never auto-recommended). The catalog affects recommendations only and never gates existing cards, Grants, or dispatches. Run `python -B -m mah models` to inspect the catalog, detected account models, and quota status (`--all` lists every unclassified ID; `--refresh` forces a live refresh).
  - **Local overrides (`models.local.toml`)**: to classify additional models or tune routing parameters, copy [`models.local.example.toml`](models.local.example.toml) to `%LOCALAPPDATA%\zMAHarness\models.local.toml` (next to `harness.local.toml`). Any syntax or schema error causes the local file to be ignored cleanly with a warning, falling back to the built-in catalog without blocking dispatch. Built-in `refused` models cannot be overridden locally.
  - **Quota awareness and caching**: checked only on card routing (`mah route`) and `mah models`, always fail-open (`unknown` never blocks dispatch). **GPT** is queried actively via `codex app-server` `account/rateLimits/read` (no inference; reset credits are never used); **Claude** is queried actively inside `mah` via `Popen` calling `claude -p "/usage" --output-format json --no-session-persistence` (the controller must never run `/usage` in a shell), protected by an anti-billing guard and CLI circuit breaker; **agy** passively derives 429 cooldowns read-only from ledger records and failed Run `agy.stderr.txt` receipts without changing the ledger schema. Detection and quota snapshots are cached in `state\routing_cache.json`; after each unsandboxed `mah dispatch`, `mah` refreshes the cache best-effort so sandboxed card routing can still reuse unexpired `tight`/`exhausted` signals up to 24 hours old.
- **Configuration location**: `%LOCALAPPDATA%\zMAHarness\harness.local.toml`, with default subdirectories `state`, `worktrees`, and `gui`. `agy-print` and in-conversation approval (`codex_prompt`) are enabled by default. CLI sessions always disable AI Credits.
- **Run audit.** `mah audit <run_id> [--json]` shows the dispatch timeline, who performed each step, and evidence integrity. It prints a Chinese timeline by default and structured output with `--json`. The command opens the Ledger in read-only mode and reports integrity issues without changing recorded state. See the [audit command guide](docs/ADAPTERS.md#派工稽核).
- **Cleaning up old data** Use `mah cleanup` to preview expired Runs, Disposable Worktrees and joint or team tasks. A finished task is eligible only after more than `privacy.retain_run_dirs_days` days since its last relevant event (default 30, override with `--older-than-days N`). Pending decisions, recovery, unconfirmed container removal and uncertain state protect the task. Cleanup retains the ledger, decisions, discussion summaries and hashes, and the report used for the decision. Repeat `mah cleanup --apply` to resume. The next development test, team collection or cleanup with `--apply` can reclaim abandoned, identifiable staging copies.
  - By default the command only lists items (JSON) and writes nothing. Add `--apply` after checking the list to delete them. Deletion cannot be undone. A setting of `0` disables cleanup. Listing still works and `--apply` is refused with exit code 2. `doctor.ps1` shows how many Runs and worktrees can be cleaned up and roughly how much space they use without deleting anything.
  - Use `mah import cleanup <review_id> --apply` separately for imported text. Existing protections still apply. All tasks using the review must have ended more than 30 days ago, measured from the latest relevant event. A card awaiting approval protects the text for exactly 30 days from creation. After removal, the source and hashes remain visible. Import the text again and issue a new card for approval.
  - Only finished Runs whose result was accepted or rejected (`accept` / `reject-result`) are deleted; `FAILED`, `FAILED_PRE_SUBMIT`, `CANCELLED` and `ABANDONED` need no decision. Unfinished Runs, successful Runs still waiting for a decision and unexpired Runs are always kept, and the list says why.
  - A Disposable Worktree is removed only when its path is `worktrees\<run_id>` and its HEAD is still the snapshot commit or the commit it was dispatched on; otherwise the worktree and the Run directory are both kept (`worktree_present`). It is also kept when it contains a symbolic link, junction or other reparse point at any depth, ignored files included (`worktree_contains_link`), or when `git status` shows any modified or untracked file (`worktree_dirty`). Both checks run when listing and again right before deleting. Cleanup never uses `git worktree remove` (on Windows it follows a junction inside the worktree and deletes the files it points to): it deletes the directory itself without following any link, then removes the registration with the `git worktree prune` described below. Orphan worktrees without a Run record are listed too and removed only when their snapshot commit message matches; one that a pending card or an active Grant still refers to is kept (`awaiting_dispatch`).
  - A Run directory that is, or contains, a symbolic link or junction is refused. Ledger rows are kept, so `mah status <run_id>` still answers after deletion (`task_evidence` becomes `missing`).
  - `git worktree prune` runs only with `--apply` and only when every prunable registration of that repository is under `worktrees`; otherwise it is only reported. When only listing, the `prune` entries mark the prune `--apply` would run with `status: 將執行` without running it. If deleting a Run directory fails (for example a locked file), that Run is kept as `delete_failed` with the error, and the other entries are still processed and reported. Snapshot commits are left to Git's own gc.
- **When a Run is stuck**: `mah cleanup` never touches unfinished Runs. If a Run is stuck (for example, every dispatch is refused with exit code 13), end it with `mah resolve <run_id> --mark-failed --reason "<reason>"`. The Run becomes `FAILED` and the Grant is not refunded. Do not delete an unfinished Run's receipts by hand, or it can no longer be collected.
- **codex-exec is always refused with exit code 17 and the message mentions system Codex configuration or Windows Codex policy**: when `C:\ProgramData\OpenAI\Codex\config.toml`, `requirements.toml`, or the `RequirementsPath` value under `HKLM\SOFTWARE\Policies\OpenAI\Codex` exists, Codex applies these system-level settings, which `--ignore-user-config` cannot block and which may change the model provider, model catalog, or tools, so zMAHarness always refuses. If you created these files yourself, remove or rename them and retry; if your organization manages them, do not work around them and use another Worker.
- **Isolated test environment**: optional, and needs Docker Desktop running with Linux containers. `mah isolation setup` checks the local Docker engine without changing it and reports whether the official image is present or unknown. Add `--confirm-download` to download the official Python image (about 43 MB) and build a local image without extra settings. Repeating it downloads nothing again. `mah isolation check` creates one empty container, verifies the network, read-only files, privileges and resource limits, removes it, and explains whether the environment is usable and what to do if not. Tests never fall back to running on the host. Only `mah team` uses it, and only for Workers that list `dev_tests`.
- **Removing the local image**　Each state directory uses about 172 MB. Preview with `mah isolation remove`. Add `--confirm-remove` to remove only the recorded image with a matching ID and exclusive tag. Images in use and the official image are retained. Repeat with the same configuration after interruption. Run setup again to restore it.
- **Team cards**　Each Worker can read the common read-only list and its own additional read-only list. Its assigned files are readable and writable.
- **Implementation models**　Collection, status, audit and new reports compare the requested name with the Claude CLI result’s `modelUsage` keys. Missing and multiple names are shown explicitly. Differences are informational. An alias such as `sonnet` answered by a full name of the same series in the built-in model catalog is listed without a reminder; anything the catalog does not recognize still gets one. Existing reports keep their original text.
- **Removing zMAHarness**: Delete `zmaharness.pth` from the Python user site-packages directory (find it with `python -m site --user-site`), the two `zmaharness` Skill directories listed above, and `%LOCALAPPDATA%\zMAHarness`, then delete the clone.
- **Worker executables**: zMAHarness looks for `claude`, `codex`, and `agy` only in absolute PATH entries and never uses a file of the same name in the current directory or a relative path; an executable that resolves inside the target project, a worktree, or a Bundle directory is always refused (exit code 14).
- **Existing installations**: Until the new configuration exists, `mah` falls back to the old `%LOCALAPPDATA%\MultiAgentHarness\harness.local.toml` (if present). After running the new setup, the new configuration takes precedence. Old Ledgers and Runs stay where they are; to query or finish an old Run, pass `--config <old config file>` before the subcommand.
- **`mah` not found in other projects**: Make sure that terminal uses the same Python as the one used during installation, and that the Python user site-packages directory is enabled. Re-run setup after moving the clone or changing Python. You can also temporarily add the engine root to `PYTHONPATH`.
- **Skill not found**: Restart the controller app or start a new conversation, then type `$zmaharness` in Codex Desktop or `/zmaharness` in Claude Code.
- **`agy` not found**: Doctor looks in PATH and in the standard install location `%LOCALAPPDATA%\agy\bin\agy.exe`. For a custom installation, set `agy_command` in the local TOML.
- **PowerShell cannot run scripts**: Check the source of the scripts and the execution policy of the machine. If allowed, you can run `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\setup.ps1` for a single process, and run Doctor the same way.

### Using zMAHarness inside the Codex sandbox

Codex's Windows workspace-write sandbox redirects `%LOCALAPPDATA%` to `...\Packages\<package name>\AC\...`, while `%USERPROFILE%` stays the same. zMAHarness recognizes this redirect automatically and reads its settings and ledger from `%USERPROFILE%\AppData\Local` instead; Doctor also shows which path source is in use.

The sandbox only allows writes to the working folder, so dispatch must run outside the sandbox. When the pre-card `mah preflight` check detects the sandbox, the card's authorization limits note that dispatch needs one approval to run outside the sandbox, and Codex asks you to approve it once at dispatch time. If dispatch still runs inside the sandbox, `mah dispatch` stops with exit code 14 before creating a Run or consuming the Grant.

You can also set the environment variable `ZMAHARNESS_HOME` to choose the zMAHarness folder (replacing `%LOCALAPPDATA%\zMAHarness`); it must be an absolute path. Once set, `setup.ps1`, Doctor and `mah` all use only that location and never fall back to the old `MultiAgentHarness` path. `state` and `worktrees` are created under it by default, so it must not be inside any Git work tree (including the zMAHarness clone itself) or inside a cloud-synced folder (such as OneDrive); otherwise the CLI refuses to load the settings.

### Optional lightweight controller settings

```toml
[controller]
light_models = []
suggested_controller = "Codex Sol High"
```

`light_models` is a list of model ID strings and defaults to an empty list. Only when the controller confirms that its current model ID exactly matches one of the entries does it offer the lightweight-controller option on T1, T2, or T5 cards. `suggested_controller` is the name of the controller to suggest switching to, defaulting to `Codex Sol High`; you perform the switch in the controller UI.

## Roadmap

- **Completed (3d)**: model catalog (`mah/model_catalog.toml`), local overrides (`models.local.toml`), account model detection (`mah models`), and quota-aware routing (`mah route`).

The following items are **planned and not yet implemented**:

- T4 (high controller quota usage) remains disabled until the next phase.

## Offline verification

Run the following commands from the root of the zMAHarness clone. The tests use synthetic data and local stand-ins.

```powershell
python -B -m unittest discover -s tests/v1 -q
python -B -m unittest discover -s tests/v2 -q
```

On Windows without Developer Mode, symlink-related tests normally show as skipped if the user cannot create symlinks. Environments with that permission still run the full assertions.

For V1 file handoff and interruption recovery rules, see the [role rules](docs/ROLES.md) and the [V1 inventory](docs/v2/V1_INVENTORY.md) (both in Chinese). To add a Worker Adapter, see [docs/ADAPTERS.md](docs/ADAPTERS.md). Keep local settings, SQLite, task records, and private verification reports on your machine. The Git whitelist only includes project code, general documentation, and de-identified test data.

## How this was built

The author defined the requirements, architecture, and acceptance criteria, and built the project in collaboration with multiple AI models:

- **Codex (GPT)**: main implementation and tests.
- **Claude**: part of the implementation, specification design, and independent acceptance review.
- **Gemini**: architecture review, and real review dispatches as a worker.

Every phase was merged only after independent review and test-based acceptance. The project itself practices zMAHarness's principles: the controller stays responsible, collaboration requires consent, and results are verified independently.

License: MIT, see [LICENSE](LICENSE). Please also see [DISCLAIMER.md](DISCLAIMER.md). To report a security issue, see [SECURITY.md](SECURITY.md).
