[CmdletBinding()]
param(
    [switch]$Offline
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'harness-config.ps1')
$script:Failed = $false
$script:LegacyLines = New-Object System.Collections.Generic.List[string]

function Report-Check {
    param([string]$Status, [string]$Name, [string]$Detail)
    if ($Status -eq '失敗') { $script:Failed = $true }
    Write-Output "[$Status] ${Name}：$Detail"
}

function Report-Legacy {
    # V1 檔案交接的項目：結束碼規則相同，訊息留到最後的「舊版相容」段落顯示。
    param([string]$Status, [string]$Name, [string]$Detail)
    if ($Status -eq '失敗') { $script:Failed = $true }
    $script:LegacyLines.Add("[$Status] ${Name}：$Detail")
}

function Find-App {
    param([string]$Name, [string]$ConfiguredPath, [string[]]$KnownPaths, [object[]]$StartApps)

    if ($ConfiguredPath) {
        try {
            $candidate = Resolve-HarnessPath $PSScriptRoot $ConfiguredPath
            if ([IO.Path]::GetExtension($candidate) -ine '.exe' -or -not [IO.File]::Exists($candidate)) {
                throw "指定的 .exe 不存在：$candidate"
            }
            Report-Legacy '通過' "$Name 安裝線索" "已找到指定檔案：$candidate"
        }
        catch { Report-Legacy '失敗' "$Name 安裝線索" $_.Exception.Message }
        return
    }

    $command = Get-Command "$Name.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) {
        Report-Legacy '通過' "$Name 安裝線索" "PATH 中有執行檔：$($command.Source)"
        return
    }
    foreach ($candidate in $KnownPaths) {
        if ($candidate -and [IO.File]::Exists($candidate)) {
            Report-Legacy '通過' "$Name 安裝線索" "已找到常見安裝位置：$candidate"
            return
        }
    }
    $entry = $StartApps | Where-Object { $_.Name -in @($Name, "OpenAI $Name", "Google $Name") } | Select-Object -First 1
    if ($entry) { Report-Legacy '通過' "$Name 安裝線索" "開始功能表有「$($entry.Name)」項目。" }
    else { Report-Legacy '需人工驗證' "$Name 安裝線索" '未偵測到安裝。請檢查桌面應用程式，或在本機設定填入執行檔路徑。' }
}

Write-Output '--- 目前環境 ---'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    Report-Check '失敗' 'Windows 11' '目前不是 Windows。'
}
else {
    try {
        $windows = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
        $build = [int]$windows.CurrentBuildNumber
        if ($build -ge 22000 -and $windows.InstallationType -eq 'Client') {
            Report-Check '通過' 'Windows 11' "組建 $build"
        }
        else { Report-Check '失敗' 'Windows 11' "組建 $build，安裝類型 $($windows.InstallationType)" }
    }
    catch { Report-Check '需人工驗證' 'Windows 11' '無法讀取 Windows 組建。' }
}

if ($PSVersionTable.PSVersion -ge [version]'5.1') {
    Report-Check '通過' 'PowerShell' $PSVersionTable.PSVersion.ToString()
}
else { Report-Check '失敗' 'PowerShell' '需要 PowerShell 5.1 以上。' }

try {
    $shared = Read-HarnessJson (Join-Path $PSScriptRoot 'config/defaults.json')
    if ($shared.routing.guiAutomationEnabled -isnot [bool] -or $shared.routing.guiAutomationEnabled -or
        $shared.routing.platformReviewRequired -ne $false -or $shared.routing.humanSupervisionRequired -ne $true) {
        throw '共用設定須維持 GUI 預設停用、平台風險告知與日常派工規則分離，以及人工監看。'
    }
    if ($shared.handoff.protocolVersion -ne 1 -or $shared.handoff.publishDoneLast -ne $true -or
        $shared.handoff.autoResendUnknown -ne $false -or $shared.quota.maxConcurrentTasks -ne 1 -or
        $shared.quota.maxSubmissionsPerTaskId -ne 1 -or $shared.quota.maxExternalSubmissionsPerPilot -ne 1 -or
        $shared.quota.stopOnPermissionPrompt -ne $true -or $shared.quota.stopOnPaymentPrompt -ne $true -or
        $shared.quota.stopOnUnknownModelOrQuota -ne $true) {
        throw '交接或額度規則與本階段的保護條件不符。'
    }
    Report-Legacy '通過' '共用設定' '已讀取版本 1，交接與額度規則符合範本。GUI 自動化維持停用。'
}
catch { Report-Legacy '失敗' '共用設定' $_.Exception.Message }

$localPath = Join-Path $PSScriptRoot '.local/settings.json'
$local = $null
if (-not [IO.File]::Exists($localPath)) {
    Report-Legacy '未使用' '本機設定' '未初始化 .local/settings.json（未使用舊版 V1 檔案交接時可忽略）。'
}
else {
    try {
        $local = Read-HarnessLocalConfig $localPath
        Report-Legacy '通過' '本機設定' '已讀取 .local/settings.json。'
    }
    catch { Report-Legacy '失敗' '本機設定' "請執行 setup.ps1 並檢查本機設定。$($_.Exception.Message)" }
}

$python = $null
$pythonCommand = $null
$storeAlias = $false
if ($local.pythonExecutable) {
    try {
        $candidate = Resolve-HarnessPath $PSScriptRoot $local.pythonExecutable
        if ([IO.Path]::GetExtension($candidate) -ieq '.exe' -and [IO.File]::Exists($candidate)) {
            $python = Get-HarnessPythonProbe $candidate
            $pythonCommand = $candidate
            if (-not $python -and $candidate -like '*\Microsoft\WindowsApps\*') { $storeAlias = $true }
        }
    }
    catch { Report-Check '失敗' 'Python 路徑' $_.Exception.Message }
}
else {
    $candidates = @(Get-Command python.exe -All -CommandType Application -ErrorAction SilentlyContinue)
    foreach ($command in $candidates) {
        $python = Get-HarnessPythonProbe $command.Source
        if ($python) {
            $pythonCommand = $command.Source
            break
        }
        if ($command.Source -like '*\Microsoft\WindowsApps\*') { $storeAlias = $true }
    }
    if (-not $python) {
        $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($launcher) {
            $python = Get-HarnessPythonProbe $launcher.Source -Launcher
            $pythonCommand = "$($launcher.Source) -3"
        }
    }
}
if ($python) { Report-Check '通過' 'Python 及 SQLite' "$python（$pythonCommand）" }
else { Report-Check '失敗' 'Python 及 SQLite' (Get-HarnessPythonFailureMessage -StoreAlias:$storeAlias) }

# 路徑只由 mah/config.py 解析；沒有可用的 Python 時沿用原本的 LOCALAPPDATA。
$paths = $null
$pathsFailed = $false
$localAppData = $env:LOCALAPPDATA
if ($python) {
    try {
        $paths = Get-HarnessPaths (Get-HarnessPathPython) $PSScriptRoot
        $localAppData = $paths.local_appdata
        $source = switch ($paths.source) {
            'ZMAHARNESS_HOME' { '由 ZMAHARNESS_HOME 指定' }
            'sandbox_redirect' { '偵測到沙盒重新導向，改用 USERPROFILE\AppData\Local' }
            default { '預設位置' }
        }
        Report-Check '通過' 'zMAHarness 路徑' "${source}：$($paths.home)"
    }
    catch {
        $pathsFailed = $true
        Report-Check '失敗' 'zMAHarness 路徑' $_.Exception.Message
    }
}

if ($local) {
    $probeFile = $null
    $created = $false
    try {
        $workspace = Resolve-HarnessPath $PSScriptRoot $local.workspace
        if (-not [IO.Directory]::Exists($workspace)) { throw "找不到工作目錄：$workspace。請先執行 setup.ps1。" }
        $probeValue = [Guid]::NewGuid().ToString('N')
        $probeFile = Join-Path $workspace ".doctor-$probeValue.tmp"
        $stream = [IO.File]::Open($probeFile, [IO.FileMode]::CreateNew)
        $created = $true
        try {
            $bytes = [Text.Encoding]::UTF8.GetBytes($probeValue)
            $stream.Write($bytes, 0, $bytes.Length)
        }
        finally { $stream.Dispose() }
        if ([IO.File]::ReadAllText($probeFile) -cne $probeValue) { throw '工作目錄回讀內容不符。' }
        [IO.File]::Delete($probeFile)
        $created = $false
        Report-Legacy '通過' '工作目錄讀寫' $workspace
    }
    catch { Report-Legacy '失敗' '工作目錄讀寫' $_.Exception.Message }
    finally {
        if ($created) {
            try { [IO.File]::Delete($probeFile) }
            catch { Report-Legacy '失敗' '工作目錄清理' "無法移除本次探針：$probeFile" }
        }
    }
}
else {
    if (-not [IO.File]::Exists($localPath)) {
        Report-Legacy '未使用' '工作目錄讀寫' '未使用舊版 V1 檔案交接（未建立 .local/settings.json）。'
    }
    else {
        Report-Legacy '需人工驗證' '工作目錄讀寫' '讀取本機設定後才可檢查工作目錄。'
    }
}

$startApps = @()
if (Get-Command Get-StartApps -ErrorAction SilentlyContinue) {
    try { $startApps = @(Get-StartApps) } catch { }
}
$antigravityPaths = @()
if ($localAppData) { $antigravityPaths += Join-Path $localAppData 'Programs/antigravity/Antigravity.exe' }
if ($env:ProgramFiles) { $antigravityPaths += Join-Path $env:ProgramFiles 'Antigravity/Antigravity.exe' }
Find-App 'Codex' $local.codexExecutable @() $startApps
Find-App 'Antigravity' $local.antigravityExecutable $antigravityPaths $startApps

$v2Settings = $null
$v2Config = $null
if ($paths) { $v2Config = $paths.config_path }
$hasV2Config = $v2Config -and [IO.File]::Exists($v2Config)
if (-not $hasV2Config) {
    $detail = if (-not $python) { '請先解決上方的 Python 問題。' }
              elseif ($pathsFailed) { '請先解決上方的 zMAHarness 路徑問題。' }
              else { "找不到 $v2Config。請執行 setup.ps1。" }
    Report-Check '失敗' 'zMAHarness TOML' $detail
}

$savedPythonPath = $env:PYTHONPATH
$locationPushed = $false
try {
    if (-not $python) { throw '請先解決上方的 Python 問題。' }
    $pathPython = Get-HarnessPathPython
    if (-not $env:LOCALAPPDATA) { throw '缺少 LOCALAPPDATA，無法從引擎以外的目錄測試。' }
    Push-Location -LiteralPath $env:LOCALAPPDATA
    $locationPushed = $true
    $origin = 'import importlib.util, pathlib, sys; spec = importlib.util.find_spec(''mah.__main__''); entry = pathlib.Path(sys.argv[1]).resolve() / ''mah'' / ''__main__.py''; sys.exit(0 if spec and pathlib.Path(spec.origin).resolve() == entry else 2)'
    & $pathPython -B -c $origin $PSScriptRoot 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '載不到此副本，請核對 PYTHONPATH 或執行 setup.ps1。' }
    $help = & $pathPython -B -m mah --help 2>&1
    if ($LASTEXITCODE -ne 0 -or ($help -join "`n") -notmatch 'zMAHarness') {
        throw '無法執行 python -B -m mah --help。'
    }
    Report-Check '通過' '目前環境 CLI' '已從專案外載入此副本並執行 --help。'
    if ($hasV2Config) {
        try {
            $readToml = 'import json, sys; from mah.config import load_config; print(json.dumps(load_config(sys.argv[1]).values[''adapters'']))'
            $configResult = & $pathPython -B -c $readToml $v2Config 2>&1
            if ($LASTEXITCODE -ne 0) { throw '無法載入本機 TOML。' }
            $v2Settings = ($configResult -join "`n") | ConvertFrom-Json
            Report-Check '通過' 'zMAHarness TOML' $v2Config
        }
        catch { Report-Check '失敗' 'zMAHarness TOML' $_.Exception.Message }
    }
}
catch {
    Report-Check '失敗' '目前環境 CLI' $_.Exception.Message
    if ($hasV2Config) {
        $detail = if ($python) { '設定檔存在，請檢查 Python 安裝後再檢查內容。' }
                  else { '請先解決上方的 Python 問題。' }
        Report-Check '需人工驗證' 'zMAHarness TOML' $detail
    }
}
finally {
    $env:PYTHONPATH = $savedPythonPath
    if ($locationPushed) { Pop-Location }
}

$agyName = if ($v2Settings.agy_command) { $v2Settings.agy_command } else { 'agy' }
$agyPath = $null
try {
    if ($agyName -match '[\\/]') {
        $candidate = Resolve-HarnessPath (Split-Path -Parent $v2Config) $agyName
        if ([IO.File]::Exists($candidate) -and [IO.Path]::GetExtension($candidate) -ieq '.exe') { $agyPath = $candidate }
    }
    else {
        $agyExe = if ($agyName.EndsWith('.exe', [StringComparison]::OrdinalIgnoreCase)) { $agyName } else { "$agyName.exe" }
        $agyPath = (Get-Command $agyExe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if (-not $agyPath -and $agyName -ceq 'agy' -and $localAppData) {
            $candidate = Join-Path $localAppData 'agy/bin/agy.exe'
            if ([IO.File]::Exists($candidate)) { $agyPath = $candidate }
        }
    }
    if ($agyPath) { Report-Check '通過' 'agy 執行檔' $agyPath }
    else { Report-Check '需人工驗證' 'agy 執行檔' '未找到 agy.exe。使用 Gemini Worker 前請安裝官方 Antigravity CLI，或檢查 TOML 的 agy_command。' }
}
catch { Report-Check '失敗' 'agy 執行檔' $_.Exception.Message }

# codex-exec 的殘餘風險：Codex 會把 CODEX_HOME 的全域指示注入 Worker，無法以設定關閉。只提示，不影響結束碼。
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } elseif ($env:USERPROFILE) { Join-Path $env:USERPROFILE '.codex' } else { $null }
if ($codexHome) {
    $globalInstructions = @('AGENTS.md', 'AGENTS.override.md') | ForEach-Object { Join-Path $codexHome $_ } |
        Where-Object { [IO.File]::Exists($_) -and (Get-Item -LiteralPath $_).Length -gt 0 }
    if ($globalInstructions) {
        Report-Check '需人工驗證' 'Codex 全域指示' ("codex-exec Worker 會注入這些檔案的內容：" + ($globalInstructions -join '、') + "。這些指示可能影響回答內容，輸出仍受 schema 與 Verifier 約束。")
    }
}

# claude 原生執行檔的解析只在 Python；沒有可用的 Python 時略過。
if ($python -and -not $pathsFailed) {
    if ($Offline) {
        Write-Output '[說明] 離線模式（-Offline）：略過外部 CLI 登入／額度查詢、帳號模型偵測與 routing_cache.json 快取寫入。'
    }
    else {
        Write-Output '[說明] 以下的 CLI 登入／額度查詢與模型偵測可能會呼叫外部 CLI、連線查詢額度並在 state/ 寫入 routing_cache.json 快取；若只要純離線、不寫快取的檢查，請改執行 .\doctor.ps1 -Offline。'
    }
    try {
        if ($Offline) {
            $claudeQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import adapter_enabled, load_config; from mah.adapters.registry import executable_lookup; c = load_config(None); e = executable_lookup(''claude-print'')(c); print(json.dumps({''found'': e is not None, ''enabled'': adapter_enabled(c, ''claude-print'')}))'
        }
        else {
            $claudeQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.preflight import preflight; r = preflight(sys.argv[1], ''claude-print''); print(json.dumps({''found'': r[''adapter_executable_found''], ''enabled'': r[''adapter_enabled'']}))'
        }
        $claudeRaw = & (Get-HarnessPathPython) -I -B -c $claudeQuery $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw '無法檢查 claude-print。' }
        $claude = ($claudeRaw -join "`n") | ConvertFrom-Json
        if (-not $claude.found) {
            Report-Check '需人工驗證' 'claude-print' '未找到 claude 原生執行檔（.exe）。使用 Claude Worker 前請安裝 Claude Code CLI，或在本機 TOML 把 claude_command 設成 claude.exe 的絕對路徑。'
        }
        elseif (-not $claude.enabled) {
            Report-Check '需人工驗證' 'claude-print' '已找到 claude 原生執行檔，但 claude-print 不在 adapters.enabled。要使用 Claude Worker，請在本機 TOML 改成 enabled = ["codex-exec", "gui-terra", "agy-print", "claude-print"]。'
        }
        else { Report-Check '通過' 'claude-print' '已啟用，並找到 claude 原生執行檔。' }
    }
    catch { Report-Check '需人工驗證' 'claude-print' $_.Exception.Message }

    # codex-exec 查設定與執行檔位置；非離線模式才執行 codex --version 與唯讀 ChatGPT 額度查詢（不推論）。
    try {
        if ($Offline) {
            $codexQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import adapter_enabled, load_config; from mah.adapters.registry import executable_lookup; c = load_config(None); e = executable_lookup(''codex-exec'')(c); print(json.dumps({''found'': e is not None, ''enabled'': adapter_enabled(c, ''codex-exec''), ''version'': None, ''quota'': ''offline'', ''quota_detail'': ''離線模式已略過''}))'
        }
        else {
            $codexQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import adapter_enabled, load_config; from mah.adapters.registry import executable_lookup; from mah.model_detect import query_cli_version_raw; from mah import login_status; c = load_config(None); e = executable_lookup(''codex-exec'')(c); v = query_cli_version_raw(c, ''codex'', e, timeout=5) if e else None; q = login_status.codex_quota_status(e) if e else (''unknown'', ''未找到執行檔''); d = login_status.local_time(q[1]) if q[0] == ''exhausted'' else q[1]; print(json.dumps({''found'': e is not None, ''enabled'': adapter_enabled(c, ''codex-exec''), ''version'': v or None, ''quota'': q[0], ''quota_detail'': d}))'
        }
        $codexRaw = & (Get-HarnessPathPython) -I -B -c $codexQuery $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw '無法檢查 codex-exec。' }
        $codex = ($codexRaw -join "`n") | ConvertFrom-Json
        $codexVersion = if ($Offline) { '離線模式未查版本' } elseif ($codex.version) { "cli_version：$($codex.version)" } else { 'cli_version：無法讀取' }
        if (-not $codex.found) {
            Report-Check '需人工驗證' 'codex-exec' '未找到 codex 原生執行檔（.exe）。使用 GPT Worker 前請安裝 Codex CLI，或在本機 TOML 把 codex_command 設成 codex.exe 的絕對路徑。'
        }
        elseif (-not $codex.enabled) {
            Report-Check '需人工驗證' 'codex-exec' "已找到 codex 原生執行檔（$codexVersion），但 codex-exec 不在 adapters.enabled。要使用 GPT Worker，請在本機 TOML 的 adapters.enabled 加入 `"codex-exec`"。"
        }
        else { Report-Check '通過' 'codex-exec' "已啟用，並找到 codex 原生執行檔（$codexVersion）。" }
        if ($codex.found) {
            switch ($codex.quota) {
                'available' { Report-Check '通過' 'ChatGPT 額度' '可用。codex-exec 與 Codex Desktop 共用同一份額度。' }
                'exhausted' { Report-Check '需人工驗證' 'ChatGPT 額度' "已用完，重設時間 $($codex.quota_detail)。codex-exec 與 Codex Desktop 共用同一份額度，出卡前檢查會先擋下。" }
                'offline' { Report-Check '需人工驗證' 'ChatGPT 額度' '離線模式（-Offline）已略過額度查詢。' }
                default { Report-Check '需人工驗證' 'ChatGPT 額度' "無法確認（$($codex.quota_detail)）；不影響出卡前檢查。" }
            }
        }
    }
    catch { Report-Check '需人工驗證' 'codex-exec' $_.Exception.Message }

    # 只統計 mah cleanup --apply 現在會刪除的項目；不刪除、不建立也不遷移帳本。
    try {
        $cleanupQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import load_config; from mah.cleanup import doctor_summary; print(json.dumps(doctor_summary(load_config(None))))'
        $cleanupRaw = & (Get-HarnessPathPython) -I -B -c $cleanupQuery $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw '無法統計可清理的舊資料。' }
        $cleanup = ($cleanupRaw -join "`n") | ConvertFrom-Json
        $megabytes = [Math]::Round($cleanup.bytes / 1MB, 1)
        if ($cleanup.runs -eq 0 -and $cleanup.worktrees -eq 0) {
            $detail = "沒有超過 $($cleanup.older_than_days) 天、可清理的 Run 或 Worktree。"
        }
        else {
            $next = if ($cleanup.disabled) { 'privacy.retain_run_dirs_days = 0，已停用 --apply。' }
                    else { '先執行 python -B -m mah cleanup 檢視清單，確認後再加 --apply 刪除。' }
            $detail = "超過 $($cleanup.older_than_days) 天、可清理的有 $($cleanup.runs) 個 Run 目錄、$($cleanup.worktrees) 個 Worktree，約 $megabytes MB。$next"
        }
        Report-Check '通過' '舊資料清理' $detail
    }
    catch { Report-Check '需人工驗證' '舊資料清理' $_.Exception.Message }

    # 檢查模型目錄與帳號偵測／額度摘要（不推論）；離線模式只檢查本機模型目錄，不查額度也不寫快取。
    if ($Offline) {
        try {
            $catalogQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import load_config; from mah.catalog import load_catalog, local_catalog_path; c = load_config(None); cat, warns = load_catalog(local_path=local_catalog_path(c)); print(json.dumps({''updated'': cat.updated if cat else None, ''local_overrides'': bool(cat and cat.local_overrides), ''warnings'': warns}))'
            $catalogRaw = & (Get-HarnessPathPython) -I -B -c $catalogQuery $PSScriptRoot
            if ($LASTEXITCODE -ne 0) { throw '無法載入本機模型目錄。' }
            $cat = ($catalogRaw -join "`n") | ConvertFrom-Json
            if ($cat.updated) {
                $catDetail = "目錄 $($cat.updated)（本機覆寫：$(if ($cat.local_overrides) { '有' } else { '無' })）；離線模式已略過帳號偵測、額度查詢與 routing_cache.json 快取寫入。"
                Report-Check '通過' '模型目錄與偵測' $catDetail
            }
            else {
                Report-Check '需人工驗證' '模型目錄與偵測' '目錄無法載入。'
            }
        }
        catch { Report-Check '需人工驗證' '模型目錄與偵測' $_.Exception.Message }
    }
    else {
    try {
        $modelsQuery = 'import json, sys; sys.path.insert(0, sys.argv[1]); from mah.config import adapter_enabled, load_config; from mah.model_detect import models_report; c = load_config(None); r = models_report(c); r[''openai_api_enabled''] = adapter_enabled(c, ''openai-api''); print(json.dumps(r))'
        $modelsRaw = & (Get-HarnessPathPython) -I -B -c $modelsQuery $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw '無法執行模型目錄與偵測檢查。' }
        $modelsInfo = ($modelsRaw -join "`n") | ConvertFrom-Json
        $cat = $modelsInfo.catalog
        $catLabel = if ($cat.updated) { "目錄 $($cat.updated)（本機覆寫：$(if ($cat.local_overrides) { '有' } else { '無' })）" } else { '目錄無法載入' }
        $detParts = New-Object System.Collections.Generic.List[string]
        $detDegraded = (-not $cat.updated) -or (@($modelsInfo.warnings).Count -gt 0)
        foreach ($prop in $modelsInfo.detection.PSObject.Properties) {
            $name = $prop.Name
            $val = $prop.Value
            if ($val.status -eq 'ok') {
                $detParts.Add("$name ok（$($val.detected_count)）")
            }
            elseif ($val.status -eq 'alias') {
                $detParts.Add("$name $($val.login)")
                if ($val.login -notin @('ok', 'disabled')) { $detDegraded = $true }
            }
            elseif ($val.status -eq 'disabled') {
                $detParts.Add("$name disabled")
            }
            else {
                $detParts.Add("$name $($val.status)")
                $detDegraded = $true
            }
        }
        $quotaParts = New-Object System.Collections.Generic.List[string]
        if ($modelsInfo.quota) {
            foreach ($prop in $modelsInfo.quota.PSObject.Properties) {
                $qName = $prop.Name
                $qVal = $prop.Value
                if ($qName -like 'local:*') { continue }
                if ($qName -like 'api:*' -and -not $modelsInfo.openai_api_enabled) { continue }
                if ($qName -like 'agy:*' -and $qVal.state -eq 'unknown') { continue }
                $pctText = ''
                if ($qVal.windows) {
                    $pcts = @($qVal.windows | ForEach-Object { "$($_.used_percent)%" })
                    if ($pcts.Count -gt 0) { $pctText = "（$($pcts -join '/')）" }
                }
                $quotaParts.Add("$qName $($qVal.state)$pctText")
            }
        }
        $summaryParts = @($catLabel, "偵測 $($detParts -join '、')")
        if ($quotaParts.Count -gt 0) { $summaryParts += "額度 $($quotaParts -join '、')" }
        if (@($modelsInfo.warnings).Count -gt 0) { $summaryParts += "警告：$((@($modelsInfo.warnings) -join '；'))" }
        $modelsStatus = if ($detDegraded) { '需人工驗證' } else { '通過' }
        Report-Check $modelsStatus '模型目錄與偵測' (($summaryParts -join '；') + '。詳見 python -B -m mah models。')
        if ($modelsInfo.cli_versions) {
            $verParts = New-Object System.Collections.Generic.List[string]
            $driftWarnings = New-Object System.Collections.Generic.List[string]
            foreach ($prop in $modelsInfo.cli_versions.PSObject.Properties) {
                $cliName = $prop.Name
                $cliVal = $prop.Value
                $verParts.Add("$cliName $($cliVal.actual)")
                if ($cliVal.status -eq 'drifted' -and $cliVal.warning) {
                    $driftWarnings.Add($cliVal.warning)
                }
            }
            if ($verParts.Count -gt 0) {
                Report-Check '通過' 'CLI 版本' ($verParts -join '、')
            }
            foreach ($drift in $driftWarnings) {
                Report-Check '警告' 'CLI 版本提醒' $drift
            }
        }
    }
    catch { Report-Check '需人工驗證' '模型目錄與偵測' $_.Exception.Message }
    }
}

Write-Output '--- 標準安裝 ---'
Write-Output '手動設定只供目前環境使用。若要在其他終端機使用 CLI 和三處 Skill，請執行 setup.ps1。'
$registered = $false
$locationPushed = $false
try {
    if (-not $python) { throw '請先解決上方的 Python 問題。' }
    if (-not $env:LOCALAPPDATA) { throw '請先檢查目前環境。' }
    Push-Location -LiteralPath $env:LOCALAPPDATA
    $locationPushed = $true
    $env:PYTHONPATH = $null
    & $pathPython -B -c 'import pathlib, site, sys; sys.exit(0 if (pathlib.Path(site.getusersitepackages()) / ''zmaharness.pth'').is_file() else 2)'
    if ($LASTEXITCODE -eq 2) {
        Report-Check '未安裝' 'zMAHarness 跨專案 CLI' '未註冊 zmaharness.pth。'
    }
    elseif ($LASTEXITCODE -ne 0) { throw '無法檢查 Python 使用者套件目錄。' }
    else {
        $registered = $true
        $help = & $pathPython -B -m mah --help 2>&1
        if ($LASTEXITCODE -ne 0 -or ($help -join "`n") -notmatch 'zMAHarness') {
            throw '無法從引擎以外的目錄執行 python -B -m mah --help。請檢查 Python 使用者安裝。'
        }
        $registration = 'import importlib.util, pathlib, site, sys; spec = importlib.util.find_spec(''mah.__main__''); pth = pathlib.Path(site.getusersitepackages()) / ''zmaharness.pth''; entry = pathlib.Path(sys.argv[1]).resolve() / ''mah'' / ''__main__.py''; sys.exit(0 if pth.is_file() and spec and pathlib.Path(spec.origin).resolve() == entry else 2)'
        & $pathPython -B -c $registration $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw '目前 python 找到其他副本，或 zmaharness.pth 尚未註冊。請重跑此副本的 setup.ps1。' }
        Report-Check '通過' 'zMAHarness 跨專案 CLI' '已從引擎以外的目錄執行 --help，並核對安裝來源。'
    }
}
catch { Report-Check '失敗' 'zMAHarness 跨專案 CLI' $_.Exception.Message }
finally {
    $env:PYTHONPATH = $savedPythonPath
    if ($locationPushed) { Pop-Location }
}

$skillSource = Join-Path $PSScriptRoot '.agents/skills/zmaharness'
$skillTargets = [ordered]@{
    'Codex 使用者技能' = '.agents/skills/zmaharness'
    'Claude Code 使用者技能' = '.claude/skills/zmaharness'
    'Antigravity 使用者技能' = '.gemini/config/skills/zmaharness'
}
foreach ($name in $skillTargets.Keys) {
    try {
        if (-not $env:USERPROFILE) { throw '找不到 USERPROFILE。' }
        $skillRoot = Join-Path $env:USERPROFILE $skillTargets[$name]
        if (-not $registered -and -not [IO.Directory]::Exists($skillRoot)) {
            Report-Check '未安裝' $name '尚未安裝使用者技能。'
            continue
        }
        foreach ($file in @(Get-HarnessSkillFiles $skillSource)) {
            $installed = Join-Path $skillRoot $file
            if (-not [IO.File]::Exists($installed)) { throw "缺少 $file，請重新執行 setup.ps1。" }
            $actual = [Convert]::ToBase64String([IO.File]::ReadAllBytes($installed))
            $expected = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $skillSource $file)))
            if ($actual -cne $expected) { throw "$file 與此副本不同，請重新執行 setup.ps1。" }
        }
        Report-Check '通過' $name $skillRoot
    }
    catch {
        $detail = if ($python) { $_.Exception.Message } else { '請先解決上方的 Python 問題。' }
        Report-Check '失敗' $name $detail
    }
}

if ($env:USERPROFILE) {
    foreach ($relativeRoot in @('.agents/skills/harness', '.claude/skills/harness')) {
        $legacyRoot = Join-Path $env:USERPROFILE $relativeRoot
        try {
            if ((Get-HarnessLegacySkillState $legacyRoot) -eq 'Project') {
                Report-Check '警告' '舊版技能' "本專案的舊版 harness 技能仍在：$legacyRoot。重新執行 setup.ps1 可移除。"
            }
        }
        catch { Report-Check '警告' '舊版技能' "無法檢查 ${legacyRoot}：$($_.Exception.Message)" }
    }
}

Write-Output '--- V1 檔案交接（舊版相容） ---'
Write-Output '以下項目只用於 V1 的 GUI 檔案交接流程；只使用 CLI Worker 時，「未使用」與「需人工驗證」的項目可以忽略。'
foreach ($line in $script:LegacyLines) { Write-Output $line }

if ($script:Failed) { exit 1 }
Write-Output '已完成可自動檢查的項目。標為「需人工驗證」的項目仍待確認。'
exit 0
