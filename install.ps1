[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$package = [IO.Path]::GetFullPath($PSScriptRoot)
$profileRoot = [Environment]::GetFolderPath('UserProfile')
$buddy = Join-Path $profileRoot '.workbuddy'
$skills = Join-Path $buddy 'skills'
$destination = Join-Path $skills 'boss-submit'
$receiptName = '.boss-submit.install.json'
$receiptPath = Join-Path $destination $receiptName

function Assert-PlainPath([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        $entry = Get-Item -LiteralPath $Path -Force
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to install through a link or junction: $Path"
        }
    }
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

foreach ($folder in @($buddy, $skills, $destination)) { Assert-PlainPath $folder }
if ($package.TrimEnd('\') -eq $destination.TrimEnd('\')) {
    Write-Output "This package is already in the WorkBuddy skills directory: $destination"
    return
}

# Only these distribution files are installable. Local profiles and runtime data
# under the unpacked folder are never candidate sources.
$payload = @(
    'SKILL.md', 'INSTALL.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md', 'install.ps1', 'requirements.txt', 'user_profile.example.json',
    'plan.json', 'rules.json', 'rule_defaults.json', 'page-ops.js', 'browser.py', 'ledger.py',
    'legacy_history.py', 'reporting.py', 'storage.py', 'policy.py', 'workflow.py', 'full_jd.py', 'tiers.py', 'round_plan.py', 'parallel_lanes.py', 'parallel_coordinator.py', 'insights.py',
    'scripts\serial_loop.py', 'scripts\run_lock.py', 'scripts\standalone.py', 'scripts\jd_reader.py',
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
} elseif ((Test-Path -LiteralPath $destination) -and
          (@(Get-ChildItem -LiteralPath $destination -Force).Count -gt 0)) {
    throw "The boss-submit directory contains an unmanaged installation. No files changed: $destination"
}

$retired = @()
foreach ($file in @('scripts\job_filter.py', 'scripts\deliver_engine.py')) {
    $target = Join-Path $destination $file
    if (-not $oldHashes.ContainsKey($file)) { continue }
    Assert-PlainPath (Split-Path -Parent $target)
    Assert-PlainPath $target
    if (Test-Path -LiteralPath $target) {
        if (-not [IO.File]::Exists($target) -or (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $oldHashes[$file]) {
            throw "Retired script has local changes. Review it before upgrading: $target. No files changed."
        }
        $retired += $target
    }
}
$hashes = [ordered]@{}
$changed = @()
foreach ($file in $payload) {
    $source = Join-Path $package $file
    $target = Join-Path $destination $file
    Assert-PlainPath (Split-Path -Parent $source)
    Assert-PlainPath $source
    Assert-PlainPath (Split-Path -Parent $target)
    Assert-PlainPath $target
    if (-not [IO.File]::Exists($source)) { throw "Incomplete package; missing $file" }
    if ([IO.Directory]::Exists($target)) { throw "File path is occupied by a directory: $target" }
    $incoming = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
    $hashes[$file] = $incoming
    if ([IO.File]::Exists($target)) {
        $installed = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
        if ($installed -eq $incoming) { continue }
        if ($oldHashes[$file] -ne $installed) {
            throw "Existing file has local changes. Merge it before upgrading: $target. No files changed."
        }
    }
    $changed += $file
}
[void][IO.Directory]::CreateDirectory($destination)
$newInstall = -not [IO.File]::Exists($receiptPath)
# On first install, the receipt also lets a later invocation complete an
# interrupted copy without adopting an unrelated pre-existing directory.
if ($newInstall) { Write-Receipt $hashes }
foreach ($file in $changed) {
    Write-InstalledFile (Join-Path $package $file) (Join-Path $destination $file)
}
foreach ($target in $retired) { Remove-Item -LiteralPath $target }
if (-not $newInstall) { Write-Receipt $hashes }
Write-Output "Installed boss-submit into $destination ($($changed.Count) files updated)."
