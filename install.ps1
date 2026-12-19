[CmdletBinding()]
param([string]$Destination)

$ErrorActionPreference = 'Stop'
$package = [IO.Path]::GetFullPath($PSScriptRoot)
$receiptName = '.boss-submit.install.json'

function Assert-PlainPath([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        $entry = Get-Item -LiteralPath $Path -Force
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to install through a link or junction: $Path"
        }
    }
}

function Get-FileDigest([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($Path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $stream.Dispose(); $sha.Dispose() }
}

function Write-InstalledFile([string]$Source, [string]$Target) {
    $parent = Split-Path -Parent $Target
    [void][IO.Directory]::CreateDirectory($parent)
    $temporary = Join-Path $parent ('.boss-submit-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::Copy($Source, $temporary, $false)
        if ([IO.File]::Exists($Target)) {
            [IO.File]::Replace($temporary, $Target, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $Target)
        }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Write-Receipt($FileHashes) {
    $data = [ordered]@{ skill = 'boss-submit'; version = 1; files = $FileHashes }
    $temporary = Join-Path $destination ('.receipt-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        $utf8 = New-Object System.Text.UTF8Encoding($false)
        [IO.File]::WriteAllText($temporary, ($data | ConvertTo-Json -Depth 4), $utf8)
        if ([IO.File]::Exists($receiptPath)) {
            [IO.File]::Replace($temporary, $receiptPath, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $receiptPath)
        }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Test-Runner([string]$Path) {
    return ([IO.File]::Exists((Join-Path $Path $receiptName)) -or
        ([IO.File]::Exists((Join-Path $Path 'SKILL.md')) -and
         [IO.File]::Exists((Join-Path $Path 'scripts\serial_loop.py'))))
}

if (-not $Destination) {
    $dataRoot = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.boss-submit'
    Assert-PlainPath $dataRoot
    $runners = @(
        if ([IO.Directory]::Exists($dataRoot)) {
            foreach ($dir in Get-ChildItem -LiteralPath $dataRoot -Directory -Filter 'dot*') {
                if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
                $candidate = Join-Path $dir.FullName 'runner'
                if (Test-Runner $candidate) { $candidate }
            }
        }
    )
    if ($runners.Count -gt 1) { throw 'Several Dot runners are installed. Pass -Destination with the runner to update.' }
    if ($runners.Count -eq 1) { $Destination = $runners[0] }
    else { $Destination = Join-Path $dataRoot 'dot\runner' }
}
$Destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
$folder = $Destination
while ($folder) {
    Assert-PlainPath $folder
    $parent = [IO.Directory]::GetParent($folder)
    if (-not $parent) { break }
    $folder = $parent.FullName
}
$receiptPath = Join-Path $Destination $receiptName
if ($package.TrimEnd('\') -eq $Destination.TrimEnd('\')) {
    Write-Output "This package is already at the selected Dot runner: $Destination"
    return
}

# Only these distribution files are installable. Local profiles and runtime data
# under the unpacked folder are never candidate sources.
$payload = @(
    'SKILL.md', 'INSTALL.md', 'references\round-plan.md', 'references\operations.md', 'references\dot-workers.md', 'README.md', 'README.en.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
    '.gitignore', 'install.ps1', 'installer-baseline.json', 'requirements.txt', 'user_profile.example.json',
    'plan.json', 'rules.json', 'rule_defaults.json', 'page-ops.js', 'browser.py', 'ledger.py',
    'job_review.py', 'legacy_history.py', 'reporting.py', 'storage.py', 'policy.py', 'workflow.py', 'full_jd.py', 'tiers.py', 'round_plan.py', 'round_revision.py', 'round_lifecycle.py',
    'execution_roles.py', 'parallel_lanes.py', 'parallel_coordinator.py', 'audit_duplicates.py', 'subagent_worker.py', 'subagent_coordinator.py', 'insights.py', 'source_lifecycle.py',
    'scripts\serial_loop.py', 'scripts\review_worker.py', 'scripts\run_lock.py', 'scripts\standalone.py', 'scripts\jd_reader.py',
    'scripts\recommend_loader.py', 'scripts\surface_cache.py',
    'scripts\keyword_evolver.py', 'scripts\selfcheck.py', 'scripts\env_check.py',
    'scripts\stats_core.py', 'scripts\report_builder.py'
)
$oldHashes = @{}
if (Test-Path -LiteralPath $receiptPath) {
    Assert-PlainPath $receiptPath
    $receipt = Get-Content -LiteralPath $receiptPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($receipt.skill -ne 'boss-submit' -or $receipt.version -ne 1 -or -not $receipt.files) {
        throw "Unrecognized installation receipt in $destination. No files changed."
    }
    foreach ($field in $receipt.files.PSObject.Properties) { $oldHashes[$field.Name] = $field.Value }
} elseif ([IO.Directory]::Exists($Destination) -and @(Get-ChildItem -LiteralPath $Destination -Force).Count) {
    if (-not (Test-Runner $Destination)) {
        throw "The selected directory does not contain a boss-submit Dot runner: $Destination"
    }
    # ZIP installs before receipts contain only public source files plus local data.
    # The baseline shipped with this package identifies unmodified release files offline.
    $baselineFile = Join-Path $package 'installer-baseline.json'
    Assert-PlainPath $baselineFile
    $baseline = Get-Content -LiteralPath $baselineFile -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($field in $baseline.files.PSObject.Properties) {
        $oldHashes[$field.Name.Replace('/', '\')] = $field.Value
    }
}

$retired = @()
foreach ($file in @('scripts\job_filter.py', 'scripts\deliver_engine.py', 'chat-receipt.js', 'chat_receipts.py', 'receipt_check.py')) {
    $target = Join-Path $destination $file
    if (-not $oldHashes.ContainsKey($file)) { continue }
    Assert-PlainPath (Split-Path -Parent $target)
    Assert-PlainPath $target
    if (Test-Path -LiteralPath $target) {
        if (-not [IO.File]::Exists($target) -or (Get-FileDigest $target) -ne $oldHashes[$file]) {
            throw "Retired script has local changes. Review it before upgrading: $target. No files changed."
        }
        $retired += $target
    }
}
$hashes = [ordered]@{}
$initialHashes = [ordered]@{}
$changed = @()
$preservedPlan = $false
foreach ($file in $payload) {
    $source = Join-Path $package $file
    $target = Join-Path $destination $file
    Assert-PlainPath (Split-Path -Parent $source)
    Assert-PlainPath $source
    Assert-PlainPath (Split-Path -Parent $target)
    Assert-PlainPath $target
    if (-not [IO.File]::Exists($source)) { throw "Incomplete package; missing $file" }
    if ([IO.Directory]::Exists($target)) { throw "File path is occupied by a directory: $target" }
    $incoming = Get-FileDigest $source
    $hashes[$file] = $incoming
    $initialHashes[$file] = $incoming
    if ([IO.File]::Exists($target)) {
        $installed = Get-FileDigest $target
        if ($installed -eq $incoming) { continue }
        if ($oldHashes[$file] -ne $installed) {
            if ($file -eq 'plan.json') {
                $preservedPlan = $true
                continue
            }
            throw "Existing file has local changes. Merge it before upgrading: $target. No files changed."
        }
        $initialHashes[$file] = $installed
    }
    $changed += $file
}
[void][IO.Directory]::CreateDirectory($destination)
$newInstall = -not [IO.File]::Exists($receiptPath)
# On first install, the receipt also lets a later invocation complete an
# interrupted copy without adopting an unrelated pre-existing directory.
if ($newInstall) { Write-Receipt $initialHashes }
foreach ($file in $changed) {
    Write-InstalledFile (Join-Path $package $file) (Join-Path $destination $file)
}
foreach ($target in $retired) { Remove-Item -LiteralPath $target }
Write-Receipt $hashes
Write-Output "Installed boss-submit for Dot at $Destination ($($changed.Count) files updated)."
if ($preservedPlan) { Write-Output 'Preserved the locally customized plan.json.' }
