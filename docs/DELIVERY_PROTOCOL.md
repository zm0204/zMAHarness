# Delivery check protocol

Revision: `phase5b-1`. Requests use `schema_version: "1.0"`; reports use SARIF
`version: "2.1.0"`. The package uses only the Python standard library (3.11+),
without a database, Adapter, model service, or Harness CLI dependency.

## Inputs and trust

A request identifies a sealed patch, base and candidate manifests, an entire
policy file, and a scan ID. Paths are absolute local paths. `diff` scans the patch;
`worktree` scans a sealed copy without Git metadata and also requires `--patch`.
Never pass a live worker directory as the scan copy.

Manifests have exactly `{"files": {"relative/path": {"sha256": "…", "bytes": 42,
"lines": 3}}}`. They describe all files, including unchanged context. Empty files
have zero lines; other files count LF bytes plus a final unterminated line.
Worktree inputs are checked against the complete candidate manifest, rejecting
extra files/directories, links, reparse points, hardlinks, and unsafe paths.

`input_digest` is SHA-256 of canonical JSON with the four keys `kind`,
`patch_sha256`, `base_manifest_sha256`, `candidate_manifest_sha256`. Hashes refer
to exact bytes. Canonical JSON uses UTF-8, sorted keys, no whitespace or final LF,
`ensure_ascii=False`, and `allow_nan=False`. Paths are not part of the digest.
Duplicate JSON keys, nonfinite numbers, and unknown versions are rejected.

Every gate requires caller-owned core evidence:

```json
{
  "input_digest": "<request digest>",
  "policy_sha256": "<SHA-256 of the entire policy file>",
  "checks": {
    "integrity": true,
    "paths": true,
    "scope": true,
    "size": true,
    "secret_patterns": true
  }
}
```

The standalone runner trusts the caller to establish these checks. It does not
prove authorization, execution completion, source freshness, round-trip patch
integrity, size policy, or secret scanning merely by accepting five booleans.
Evidence from a worker is not authoritative. Missing, false, non-boolean, or
digest-mismatched evidence blocks every branch before any checker can start.
Detailed core failures belong in a separate caller-owned receipt; do not log
secret matches or surrounding source text.

## SARIF subset

The bundled schemas define structural requirements. The validator additionally
checks module identity, manifest references, invocation status, and aggregate
limits. Only local schema references are used; no schema is downloaded.

- Each run declares `tool.driver.name`, `version`, `rules`, `results`, and
  `properties.{input_digest,scan_id,status,coverage,ruleset_sha256}`.
- Results require `ruleId`, `message.text`, and `locations` (possibly empty).
  Missing `level` means `warning` → medium. `error` → high; `note` → low.
  `properties.severity: critical` requires explicit `level: error`; `info`
  requires explicit `level: note`. `none` and contradictions are rejected.
- `result.properties.side` selects `before` (base) or default `after` (candidate)
  for all locations in that result. Old `location.properties.side` is rejected.
  File URIs are repository-relative, decoded once, without external references,
  base URI indirection, traversal, encoded separators, or Windows device names.
  Regions must be ordered and within their selected manifest. Fix regions always
  refer to the candidate. Fixes are suggestions and are never executed.
- Remediation and fixes are optional. Missing guidance appears as `無修補指引`.
  Provided strings and fix paths/regions remain subject to validation.
- Present invocations require boolean `executionSuccessful`. A false value
  requires at least one `toolExecutionNotifications[].message.text` and forces
  effective error even with `status: complete` and empty results. Error-level
  notifications also force error. Warning/note diagnostics remain visible.
- `properties.errors` is optional. If provided, entries require code/message;
  complete plus nonempty errors is invalid. Error status needs errors or a
  standard failed invocation. A later successful run cannot erase an error.
- Limits: 2 MiB raw report, 1,000 findings across all runs, and schema string and
  location limits. Finding IDs are `<raw report SHA-256>:<1-based result number
  across all runs>`. Pass, suppression, and baseline metadata never hide high
  findings. Unknown non-behavioral metadata does not affect verdicts.

## Runner and reports

Trusted module configuration remains an array of
`{argv,name,version,ruleset_sha256}`. Executables must be absolute (native `.exe`
on Windows). Scripts, rules, and config file arguments must be absolute files
under caller-selected deployment roots, outside source/worker/scan inputs.
Use `--module-root` for these deployments and `--source-root` for each source or
worker root; repeat either flag as needed. These roots must come from trusted
caller configuration. Interpreter inline code and module lookup are rejected.
The caller must include transitive dependencies not named in argv in its trusted
deployment policy; this runner is a process supervisor, not a filesystem sandbox.

Each module gets a fresh cwd/environment and `shell=False`, with a Windows Job
assigned to a waiting launcher before checker startup, or a Linux subreaper with
procfs. Time limits default to 120 seconds per module and 300 total, with about
five seconds for process cleanup. Unconfirmed containment/cleanup blocks.
Raw SARIF and combined stdout/stderr are each bounded at 2 MiB; this is bounded
reading/counting, not a disk quota. Inputs, policy, executable/script/config/rules,
launcher, validator, and schemas are rechecked around execution. Unsafe temporary
outputs are retained for diagnosis instead of traversing links during cleanup.

`run_gate(..., save_report=callback)` calls `callback(raw_bytes, module_metadata)`
before deleting the report directory, including for invalid bounded reports.
The callback must durably preserve the exact bytes or raise; failure blocks.
Without a callback, exact raw bytes are returned in `modules[].report_base64`.
Results include raw report/config/material/schema hashes and protocol revision
for the caller to bind into a check receipt. No mutable receipt is written here.

No modules: READY, `coverage: core-only`, `modules: []`, and
`未做外掛程式分析`. Configured modules never fall back to core-only on error.
Complete valid modules without high/critical findings yield READY; all other
cases yield BLOCKED. Coverage stays as reported; diff coverage is never expanded
to worktree. Categories are `artifact_invalid`, `stale`, `core_failed`,
`checker_error`, and `finding_high`. Only the last category with every core and
configured module complete can be considered for an explicit user override by a
separate caller. This package neither records overrides nor exports patches.

## 委派實作出卡與交付驗收

使用者明確要求委派實作後，主控可用 `mah delegate prepare` 核對 Claude CLI
版本、建立 `directory-v1` 快照，並將 T5 卡片全文印到終端機。此步驟只以
`--version` 呼叫 Claude CLI。卡片輸入檔另交給 `mah card create`；正式 Claude
寫入權限仍由 Adapter registry 決定。

```powershell
mah delegate prepare --repo C:/work/toy --task-file C:/control/task.md --scope-file C:/control/scope.json --output C:/control/card.json --task-key sequence --model sonnet --effort low --timeout 180 --ttl-minutes 30
mah card create --file C:/control/card.json
$cardId = (Get-Content -Raw C:/control/card.json | ConvertFrom-Json).card_id
mah card show $cardId --json
```

`scope.json` 範例。請將驗收的環境政策 SHA-256 換成主控實際採用的政策雜湊。

```json
{
  "read_scope": ["test_sequence.py"],
  "write_scope": [
    {"path": "sequence.py", "action": "modify"},
    {"path": "expected.txt", "action": "create"}
  ],
  "limits": {"max_changed_paths": 2, "max_changed_lines": 40},
  "modules": [],
  "module_roots": [],
  "acceptance_plan": [
    {
      "test_id": "sequence",
      "argv": ["C:/Python313/python.exe", "-B", "-m", "unittest", "test_sequence"],
      "cwd_relative": ".",
      "environment_policy_sha256": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    }
  ]
}
```

寫入動作接受 `create`、`modify`、`delete`。未指定的交付上限使用預設值。
可另用 `snapshot_limits` 調低快照的 `max_files`、`max_bytes`、
`max_file_bytes`，檢查模組格式與部署根沿用上節。若任務文字需要預先填入 Run ID，
出卡時用 `mah delegate prepare --run-id` 指定。取得使用者同意後，主控用
`card show --json` 的 `content_sha256` 走 `mah grant approve`，再用卡片的工作目錄及
原始任務檔執行 `mah dispatch`。省略 `--run-id` 會自動帶入卡片綁定的
`delivery_scope.snapshot.run_id`。若指定不同的 ID，派工會在預留前拒絕，核准仍可使用。

審查並匯出已通過閘門的 patch 後，把封存的 `base` 逐位元組複製到一個全新的
獨立驗收目錄。檢查與套用都指定 `-c core.autocrlf=false`，避免 Git 轉換換行。

```powershell
$sealedBase = 'C:\control\runs\<run-id>\delivery\<run-id>\base'
$acceptance = 'C:\control\acceptance-new'
$patch = 'C:\control\reviewed.patch'
Copy-Item -LiteralPath $sealedBase -Destination $acceptance -Recurse
git -C $acceptance -c core.autocrlf=false apply --check -- $patch
git -C $acceptance -c core.autocrlf=false apply -- $patch
```

套用成功後，在驗收目錄依卡片列出的計畫執行測試，把測試日誌存到目錄外，再以
`mah verify <run-id> --evidence-file <驗收證據>` 驗證。若收到換行轉換訊息，
從封存的 `base` 重新建立驗收目錄、套用並產生新證據。

## Standalone use

Copy the entire `mah/delivery_protocol/` directory anywhere. Keep its empty
`__init__.py`, the three Python files, and both files in `schema/`. From that
directory:

```console
python -B validator.py --request /control/request.json --report /control/report.sarif
python -B runner.py --request /control/request.json --modules /control/modules.json --core-evidence /control/core.evidence.json --module-root /trusted/checkers --source-root /source/repo
```

For a worktree request append `--patch /control/artifact.patch`. In a repository,
`python -B -m mah.delivery_protocol.runner` accepts the same arguments. For a
copied package named `delivery_protocol`, use `python -B -m delivery_protocol.runner`.
READY exits 0, BLOCKED exits 1. Validator READY describes only the supplied report;
the runner additionally requires core evidence and all configured modules.

Copy `tests/delivery_protocol/` alongside the copied package as `tests/`, then run
`python -B -m unittest discover -s tests -q` from their parent directory. No pip
install or Harness files are needed. Fixtures include raw and normalized Semgrep
SARIF and a standard-library normalization example; Semgrep is not required.
Normalization preserves raw/report hashes separately and materializes the
tool's explicit error level so its high finding remains BLOCKED. Fixture migration
is recorded in `tests/delivery_protocol/fixture-migration.json`. These fixtures do
not establish compatibility with other SARIF producers.
